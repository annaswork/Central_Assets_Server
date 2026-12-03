"""Admin controller for managing Managers, reviewing messages and proposals, and approving access requests."""

from datetime import datetime
from pathlib import Path
import re
import shutil
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError

from authorization.encryption import decrypt_password, encrypt_password, hash_password
from authorization.totp import verify_and_consume_backup_code, verify_totp_code
from config.paths import CENTRAL_DATA_DIR, build_central_static_url, get_asset_dir
from controller.app_instance_controller import create_app_instance
from controller.asset_controller import create_asset, get_asset, update_asset
from controller.base_controller import serialize_mongo_doc, serialize_mongo_docs
from controller.category_controller import create_category
from controller.override_controller import update_item_settings_and_overrides
from controller.subcategory_controller import create_subcategory
from controller.super_category_controller import create_super_category
from database.collections import (
    ADMIN_USERS,
    API_KEYS,
    APP_INSTANCE_ACCESS,
    APP_INSTANCE_ACCESS_REQUESTS,
    APP_INSTANCES,
    ASSETS,
    CATEGORIES,
    INSTANCE_ASSETS,
    INSTANCE_CATEGORIES,
    INSTANCE_SUBCATEGORIES,
    MANAGERS,
    MESSAGES,
    SUBCATEGORIES,
)
from database.models.app_instance import AppInstanceCreate
from database.models.asset import AssetCreate, AssetUpdate
from database.models.category import CategoryCreate
from database.models.subcategory import SubcategoryCreate
from database.models.super_category import SuperCategoryCreate
from utils.datetimes import utc_now
from utils.errors import ConflictError, NotFoundError, UnauthorizedError, ValidationError
from utils.file_utils import with_content_version
from utils.ids import to_object_id
from utils.slugify import slugify


# =========================================================================
# 1. Manager Account Management
# =========================================================================

async def list_managers(db: AsyncIOMotorDatabase) -> list[dict[str, Any]]:
    """List all manager accounts with instance counts and accessible instances (owned + granted)."""
    cursor = db[MANAGERS].find({}).sort("created_at", -1)
    managers = await cursor.to_list(length=1000)
    serialized = serialize_mongo_docs(managers)

    for m in serialized:
        m_oid = to_object_id(m["id"])

        # 1. Fetch owned instances (created for/by this manager)
        owned_cursor = db[APP_INSTANCES].find(
            {"$or": [{"owner_id": m_oid}, {"owner_id": str(m_oid)}]}
        )
        owned_docs = await owned_cursor.to_list(length=1000)
        owned_instances = serialize_mongo_docs(owned_docs)
        for oi in owned_instances:
            oi["is_owner"] = True

        # 2. Fetch granted instances (granted via APP_INSTANCE_ACCESS)
        grants_cursor = db[APP_INSTANCE_ACCESS].find(
            {"$or": [{"manager_id": m_oid}, {"manager_id": str(m_oid)}]}
        )
        grants = await grants_cursor.to_list(length=1000)
        granted_inst_ids = [to_object_id(g["app_instance_id"]) for g in grants]

        granted_instances = []
        if granted_inst_ids:
            inst_cursor = db[APP_INSTANCES].find({"_id": {"$in": granted_inst_ids}})
            inst_docs = await inst_cursor.to_list(length=1000)
            granted_instances = serialize_mongo_docs(inst_docs)
            for gi in granted_instances:
                gi["is_owner"] = False

        # 3. Combine and deduplicate
        accessible_map: dict[str, Any] = {}
        for oi in owned_instances:
            accessible_map[oi["id"]] = oi
        for gi in granted_instances:
            if gi["id"] not in accessible_map:
                accessible_map[gi["id"]] = gi

        combined_instances = list(accessible_map.values())
        m["granted_instances"] = combined_instances
        m["granted_instances_count"] = len(combined_instances)
        m["owned_instances_count"] = len(owned_instances)
        m["can_access_central_data"] = bool(m.get("can_access_central_data", True))

    return serialized


async def grant_instance_access(
    db: AsyncIOMotorDatabase, manager_id: str, app_instance_id: str, admin_id: str | None = None
) -> dict[str, Any]:
    """Grant a manager access to a specific app instance."""
    m_oid = to_object_id(manager_id)
    inst_oid = to_object_id(app_instance_id)

    manager = await db[MANAGERS].find_one({"_id": m_oid})
    if not manager:
        raise NotFoundError("Manager account not found")

    instance = await db[APP_INSTANCES].find_one({"_id": inst_oid})
    if not instance:
        raise NotFoundError("App instance not found")

    # If manager already owns this instance, no need to grant
    if instance.get("owner_id") in [m_oid, str(m_oid)]:
        raise ConflictError(f"Manager already owns '{instance['name']}'.")

    now = utc_now()
    doc = {
        "manager_id": m_oid,
        "app_instance_id": inst_oid,
        "granted_by": to_object_id(admin_id) if admin_id else None,
        "created_at": now,
        "updated_at": now,
    }

    try:
        res = await db[APP_INSTANCE_ACCESS].update_one(
            {"manager_id": m_oid, "app_instance_id": inst_oid},
            {"$setOnInsert": doc},
            upsert=True,
        )
    except DuplicateKeyError:
        pass

    return {"success": True, "message": f"Access granted to '{instance['name']}'."}


async def revoke_instance_access(
    db: AsyncIOMotorDatabase, manager_id: str, app_instance_id: str
) -> dict[str, Any]:
    """Revoke a manager's access to an app instance (clears both grants and ownership)."""
    m_oid = to_object_id(manager_id)
    inst_oid = to_object_id(app_instance_id)

    # 1. Delete from access grants
    res = await db[APP_INSTANCE_ACCESS].delete_many(
        {
            "$or": [
                {"manager_id": m_oid, "app_instance_id": inst_oid},
                {"manager_id": str(m_oid), "app_instance_id": str(inst_oid)},
                {"manager_id": m_oid, "app_instance_id": str(inst_oid)},
                {"manager_id": str(m_oid), "app_instance_id": inst_oid},
            ]
        }
    )

    # 2. If the manager owns this instance (e.g. newly created app), clear owner_id so access is completely revoked
    upd = await db[APP_INSTANCES].update_many(
        {
            "_id": inst_oid,
            "$or": [{"owner_id": m_oid}, {"owner_id": str(m_oid)}],
        },
        {"$set": {"owner_id": None, "updated_at": utc_now()}},
    )

    now = utc_now()

    # 3. Update corresponding access or creation requests for this manager & app to revoked
    await db[APP_INSTANCE_ACCESS_REQUESTS].update_many(
        {
            "$and": [
                {
                    "$or": [
                        {"requesting_manager_id": m_oid},
                        {"requesting_manager_id": str(m_oid)},
                        {"manager_id": m_oid},
                        {"manager_id": str(m_oid)},
                    ]
                },
                {
                    "$or": [
                        {"app_instance_id": inst_oid},
                        {"app_instance_id": str(inst_oid)},
                        {"created_instance_id": inst_oid},
                        {"created_instance_id": str(inst_oid)},
                    ]
                },
            ],
            "status": "approved",
        },
        {"$set": {"status": "revoked", "revoked_at": now, "updated_at": now}},
    )

    inst = await db[APP_INSTANCES].find_one({"_id": inst_oid})
    inst_name = inst.get("name", "App Instance") if inst else "App Instance"

    # 4. Post notification message for manager
    try:
        notification_msg = {
            "manager_id": m_oid,
            "sender_role": "admin",
            "sender_id": None,
            "sender_name": "System Administrator",
            "subject": f"Access Revoked: {inst_name}",
            "content": f"Access to App Instance '{inst_name}' has been revoked by administrators.",
            "payload_type": None,
            "data_payload": None,
            "status": "unread",
            "created_at": now,
            "updated_at": now,
        }
        await db[MESSAGES].insert_one(notification_msg)
        await db[MANAGERS].update_one(
            {"_id": m_oid},
            {"$set": {"has_active_thread": True, "updated_at": now}},
        )
    except Exception:
        pass

    return {
        "success": True,
        "message": f"Access to '{inst_name}' has been revoked.",
        "revoked_count": res.deleted_count + upd.modified_count,
    }


async def delete_manager_account(
    db: AsyncIOMotorDatabase, manager_id: str, admin_id: str | None = None
) -> dict[str, Any]:
    """Delete a manager account non-destructively, transferring owned apps and API keys to Admin."""
    m_oid = to_object_id(manager_id)
    manager = await db[MANAGERS].find_one({"_id": m_oid})
    if not manager:
        raise NotFoundError("Manager account not found")

    now = utc_now()
    prev_username = manager.get("username")
    owner_match = {"$or": [{"owner_id": m_oid}, {"owner_id": str(m_oid)}]}

    # Preserve all owned App Instances (and all instance_* content/overrides/analytics) and reassign rights to Admin
    inst_set: dict[str, Any] = {
        "owner_id": None,
        "ownership_transferred_to": "admin",
        "previous_owner_id": m_oid,
        "previous_owner_username": prev_username,
        "transferred_at": now,
        "updated_at": now,
    }
    if admin_id:
        try:
            inst_set["transferred_to_admin_id"] = to_object_id(admin_id)
        except Exception:
            inst_set["transferred_to_admin_id"] = admin_id
    inst_res = await db[APP_INSTANCES].update_many(owner_match, {"$set": inst_set})

    # Preserve all API Keys created/owned by this manager and transfer management rights to Admin
    key_set: dict[str, Any] = {
        "owner_id": to_object_id(admin_id) if admin_id else None,
        "owner_role": "admin",
        "previous_owner_id": m_oid,
        "previous_owner_username": prev_username,
        "transferred_at": now,
        "updated_at": now,
    }
    key_res = await db[API_KEYS].update_many(owner_match, {"$set": key_set})
    from authorization.api_key import invalidate_api_key_cache

    invalidate_api_key_cache()

    # Remove manager-specific access grants and pending access requests
    await db[APP_INSTANCE_ACCESS].delete_many({"$or": [{"manager_id": m_oid}, {"manager_id": str(m_oid)}]})
    await db[APP_INSTANCE_ACCESS_REQUESTS].delete_many(
        {"$or": [{"requesting_manager_id": m_oid}, {"requesting_manager_id": str(m_oid)}]}
    )

    # Remove ordinary chat messages, preserving any unreviewed structured proposals for Admin review if present
    await db[MESSAGES].delete_many(
        {
            "$or": [{"manager_id": m_oid}, {"manager_id": str(m_oid)}],
            "$nor": [{"payload_type": {"$ne": None}, "status": {"$in": ["unread", "read"]}}],
        }
    )

    # Delete manager account document
    await db[MANAGERS].delete_one({"_id": m_oid})

    return {
        "success": True,
        "deleted_manager_id": str(m_oid),
        "reassigned_instances_count": inst_res.modified_count,
        "reassigned_keys_count": key_res.modified_count,
        "message": (
            f"Manager '{prev_username}' deleted. Reassigned {inst_res.modified_count} app instance(s) "
            f"and {key_res.modified_count} API key(s) to Admin."
        ),
    }


async def _verify_admin_2fa(
    db: AsyncIOMotorDatabase, admin_id: str, two_factor_code: str
) -> dict[str, Any]:
    """Helper to verify Admin's 2FA (TOTP code or backup code)."""
    from controller.authorization_controller import verify_actor_2fa

    return await verify_actor_2fa(
        db,
        ADMIN_USERS,
        admin_id,
        two_factor_code,
        actor_label="Admin",
        setup_hint="Security settings",
    )


async def admin_verify_and_reveal_manager_password(
    db: AsyncIOMotorDatabase,
    admin_id: str,
    manager_id: str,
    two_factor_code: str,
) -> dict[str, Any]:
    """Verify admin's 2FA and reveal manager's password (if lost)."""
    await _verify_admin_2fa(db, admin_id, two_factor_code)

    m_oid = to_object_id(manager_id)
    manager = await db[MANAGERS].find_one({"_id": m_oid})
    if not manager:
        raise NotFoundError("Manager account not found.")

    encrypted_pw = manager.get("encrypted_password")
    if not encrypted_pw:
        return {
            "success": False,
            "has_encrypted_password": False,
            "manager_id": str(manager["_id"]),
            "username": manager["username"],
            "message": "This manager account was registered prior to encrypted credential storage. You can set a new password below.",
        }

    try:
        decrypted = decrypt_password(encrypted_pw)
        return {
            "success": True,
            "has_encrypted_password": True,
            "manager_id": str(manager["_id"]),
            "username": manager["username"],
            "password": decrypted,
        }
    except Exception as exc:
        return {
            "success": False,
            "has_encrypted_password": True,
            "manager_id": str(manager["_id"]),
            "username": manager["username"],
            "error": "Failed to decrypt password: key mismatch or corrupted cipher.",
        }


async def admin_reset_manager_password(
    db: AsyncIOMotorDatabase,
    admin_id: str,
    manager_id: str,
    two_factor_code: str,
    new_password: str,
) -> dict[str, Any]:
    """Verify admin's 2FA and set/reset manager's password."""
    await _verify_admin_2fa(db, admin_id, two_factor_code)

    clean_new_pw = (new_password or "").strip()
    if len(clean_new_pw) < 8:
        raise ValidationError("New password must be at least 8 characters long.")

    m_oid = to_object_id(manager_id)
    manager = await db[MANAGERS].find_one({"_id": m_oid})
    if not manager:
        raise NotFoundError("Manager account not found.")

    pw_hash = hash_password(clean_new_pw)
    encrypted_pw = encrypt_password(clean_new_pw)

    await db[MANAGERS].update_one(
        {"_id": m_oid},
        {
            "$set": {
                "password_hash": pw_hash,
                "encrypted_password": encrypted_pw,
                "updated_at": utc_now(),
            }
        },
    )

    return {
        "success": True,
        "manager_id": str(manager["_id"]),
        "username": manager["username"],
        "password": clean_new_pw,
        "message": f"Password for manager '{manager['username']}' updated successfully.",
    }


async def set_manager_central_access(
    db: AsyncIOMotorDatabase,
    manager_id: str,
    can_access: bool,
) -> dict[str, Any]:
    """Allow or restrict a manager's access to viewing and importing Central Data."""
    m_oid = to_object_id(manager_id)
    manager = await db[MANAGERS].find_one({"_id": m_oid})
    if not manager:
        raise NotFoundError("Manager account not found.")

    allowed = bool(can_access)
    await db[MANAGERS].update_one(
        {"_id": m_oid},
        {"$set": {"can_access_central_data": allowed, "updated_at": utc_now()}},
    )
    updated = await db[MANAGERS].find_one({"_id": m_oid}, {"password_hash": 0, "encrypted_password": 0, "totp_secret": 0, "backup_codes": 0})
    doc = serialize_mongo_doc(updated)
    doc["can_access_central_data"] = bool(doc.get("can_access_central_data", True))
    from utils.perf_cache import user_profile_cache

    user_profile_cache.delete(("manager", str(m_oid)))
    return doc


# =========================================================================
# 2. Admin Messaging & Proposal Review
# =========================================================================

async def list_message_threads(db: AsyncIOMotorDatabase) -> list[dict[str, Any]]:
    """List all message threads grouped by manager."""
    pipeline = [
        {"$match": {"manager_id": {"$ne": None}, "channel_type": {"$ne": "admin_direct"}}},
        {"$sort": {"created_at": -1}},
        {
            "$group": {
                "_id": "$manager_id",
                "last_message": {"$first": "$$ROOT"},
                "total_messages": {"$sum": 1},
                "unread_count": {
                    "$sum": {
                        "$cond": [
                            {"$and": [{"$eq": ["$status", "unread"]}, {"$eq": ["$sender_role", "manager"]}]},
                            1,
                            0,
                        ]
                    }
                },
            }
        },
        {"$sort": {"last_message.created_at": -1}},
    ]

    grouped = await db[MESSAGES].aggregate(pipeline).to_list(length=1000)
    threads = []
    seen_manager_ids = set()

    for g in grouped:
        manager_oid = to_object_id(g["_id"])
        manager = await db[MANAGERS].find_one({"_id": manager_oid})
        last_msg_raw = g.get("last_message") or {}
        if not manager:
            if not last_msg_raw:
                continue
            archived_name = last_msg_raw.get("sender_name") or "Deleted Manager"
            threads.append(
                {
                    "manager_id": str(manager_oid),
                    "manager_name": f"{archived_name} (Deleted)",
                    "manager_email": None,
                    "total_messages": g["total_messages"],
                    "unread_count": g["unread_count"],
                    "last_message": serialize_mongo_doc(last_msg_raw),
                    "is_deleted": True,
                }
            )
            seen_manager_ids.add(str(manager_oid))
            continue
        if manager.get("has_active_thread") is False and g.get("total_messages", 0) == 0:
            continue

        seen_manager_ids.add(str(manager["_id"]))
        manager_name = manager["username"] if manager else "Unknown Manager"
        last_msg = serialize_mongo_doc(g["last_message"]) if g.get("last_message") else None
        threads.append(
            {
                "manager_id": str(manager["_id"]),
                "manager_name": manager_name,
                "manager_email": manager.get("email") if manager else None,
                "total_messages": g["total_messages"],
                "unread_count": g["unread_count"],
                "last_message": last_msg,
            }
        )

    # Also include managers with has_active_thread: True whose messages were cleared (0 messages)
    cleared_managers = await db[MANAGERS].find(
        {"has_active_thread": True, "_id": {"$nin": [to_object_id(mid) for mid in seen_manager_ids]}}
    ).to_list(length=100)

    for m in cleared_managers:
        threads.append(
            {
                "manager_id": str(m["_id"]),
                "manager_name": m.get("display_name") or m["username"],
                "manager_email": m.get("email"),
                "total_messages": 0,
                "unread_count": 0,
                "last_message": None,
            }
        )

    return threads


async def get_thread_messages(
    db: AsyncIOMotorDatabase, manager_id: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Retrieve full message history for a manager and mark manager messages as read."""
    m_oid = to_object_id(manager_id)
    manager = await db[MANAGERS].find_one({"_id": m_oid})

    # Mark incoming messages as read
    await db[MESSAGES].update_many(
        {"manager_id": m_oid, "sender_role": "manager", "status": "unread"},
        {"$set": {"status": "read", "updated_at": utc_now()}},
    )

    cursor = db[MESSAGES].find(
        {"$or": [{"manager_id": m_oid}, {"manager_id": str(m_oid)}]}
    ).sort("created_at", 1)
    docs = await cursor.to_list(length=1000)

    if not manager:
        if not docs:
            raise NotFoundError("Manager account not found")
        archived_name = docs[0].get("sender_name") or "Deleted Manager"
        manager = {
            "_id": m_oid,
            "username": f"{archived_name} (Deleted)",
            "display_name": f"{archived_name} (Deleted)",
            "email": None,
            "is_deleted": True,
        }

    return serialize_mongo_doc(manager), serialize_mongo_docs(docs)  # type: ignore


async def clear_conversation(
    db: AsyncIOMotorDatabase, manager_id: str
) -> dict[str, Any]:
    """Permanently delete all messages in this conversation while keeping the thread in the conversation list."""
    m_oid = to_object_id(manager_id)
    manager = await db[MANAGERS].find_one({"_id": m_oid})
    if not manager:
        raise NotFoundError("Manager account not found")

    res = await db[MESSAGES].delete_many(
        {"$or": [{"manager_id": m_oid}, {"manager_id": str(m_oid)}]}
    )
    await db[MANAGERS].update_one(
        {"_id": m_oid},
        {"$set": {"has_active_thread": True, "updated_at": utc_now()}},
    )
    return {"success": True, "deleted_count": res.deleted_count}


async def delete_chat_thread(
    db: AsyncIOMotorDatabase, manager_id: str
) -> dict[str, Any]:
    """Permanently delete all messages and remove the chat thread from the admin inbox."""
    m_oid = to_object_id(manager_id)
    manager = await db[MANAGERS].find_one({"_id": m_oid})
    res = await db[MESSAGES].delete_many(
        {"$or": [{"manager_id": m_oid}, {"manager_id": str(m_oid)}]}
    )
    if manager:
        await db[MANAGERS].update_one(
            {"_id": m_oid},
            {"$set": {"has_active_thread": False, "updated_at": utc_now()}},
        )
    elif res.deleted_count == 0:
        raise NotFoundError("Manager account not found")
    return {"success": True, "deleted_count": res.deleted_count}


async def admin_reply_message(
    db: AsyncIOMotorDatabase,
    manager_id: str,
    admin_id: str,
    admin_name: str,
    content: str,
    subject: str | None = None,
) -> dict[str, Any]:
    """Send an Admin reply message into the manager's thread."""
    if not content or not content.strip():
        raise ValidationError("Reply content cannot be empty.")

    m_oid = to_object_id(manager_id)
    now = utc_now()

    doc: dict[str, Any] = {
        "manager_id": m_oid,
        "sender_role": "admin",
        "sender_id": to_object_id(admin_id),
        "sender_name": admin_name or "Administrator",
        "subject": subject.strip() if subject else None,
        "content": content.strip(),
        "payload_type": None,
        "data_payload": None,
        "status": "read",
        "created_at": now,
        "updated_at": now,
    }

    res = await db[MESSAGES].insert_one(doc)
    await db[MANAGERS].update_one(
        {"_id": m_oid},
        {"$set": {"has_active_thread": True, "updated_at": now}},
    )
    doc["_id"] = res.inserted_id
    return serialize_mongo_doc(doc)  # type: ignore


async def apply_message_proposal_to_central(
    db: AsyncIOMotorDatabase,
    message_id: str,
    category_id: str | None = None,
    sub_category_id: str | None = None,
    super_category_id: str | None = None,
) -> dict[str, Any]:
    """Review and apply a manager's structured proposal payload into central library data.

    For a category, `super_category_id` is the admin's choice ('' = none); None keeps the proposed one.
    """
    msg_oid = to_object_id(message_id)
    msg = await db[MESSAGES].find_one({"_id": msg_oid})
    if not msg:
        raise NotFoundError("Message not found")

    payload_type = (msg.get("payload_type") or "").lower()
    data_payload = msg.get("data_payload") or {}

    if not payload_type or not data_payload:
        raise ValidationError("This message does not contain a structured data proposal.")

    created_record = None

    if payload_type == "super_category":
        name = data_payload.get("name")
        if not name or not str(name).strip():
            raise ValidationError("Proposed super category requires a valid name.")
        created_record = await create_super_category(
            db,
            SuperCategoryCreate(
                name=str(name).strip(),
                thumbnail_url=data_payload.get("thumbnail_url"),
                image_url=data_payload.get("image_url"),
            ),
        )

    elif payload_type == "category":
        name = data_payload.get("name")
        if not name or not str(name).strip():
            raise ValidationError("Proposed category requires a valid name.")
        sup_id = data_payload.get("super_category_id") if super_category_id is None else super_category_id
        cat_create = CategoryCreate(
            name=str(name).strip(),
            thumbnail_url=data_payload.get("thumbnail_url"),
            image_url=data_payload.get("image_url"),
            super_category_id=sup_id or None,
        )
        created_record = await create_category(db, cat_create)

    elif payload_type == "subcategory":
        name = data_payload.get("name")
        cat_id = category_id or data_payload.get("category_id") or data_payload.get("categoryId")
        if not name or not str(name).strip():
            raise ValidationError("Proposed subcategory requires a valid name.")
        if not cat_id:
            raise ValidationError("Proposed subcategory requires a parent categoryId.")
        sub_create = SubcategoryCreate(
            name=str(name).strip(),
            categoryId=str(cat_id),
            thumbnail_url=data_payload.get("thumbnail_url"),
            image_url=data_payload.get("image_url"),
        )
        created_record = await create_subcategory(db, sub_create)

    elif payload_type == "asset":
        name = data_payload.get("name")
        clean_cat = category_id.strip() if category_id and category_id.strip() else None
        clean_sub = sub_category_id.strip() if sub_category_id and sub_category_id.strip() else None

        cat_id = clean_cat or data_payload.get("category_id") or data_payload.get("categoryId")
        sub_id = clean_sub or (
            data_payload.get("sub_category_id") or data_payload.get("subCategoryId")
            if category_id is None
            else None
        )
        if not name or not str(name).strip():
            raise ValidationError("Proposed asset requires a valid name.")
        if not cat_id or not sub_id:
            raise ValidationError("Proposed asset requires categoryId and subCategoryId.")

        media_url = data_payload.get("media_url") or data_payload.get("thumbnail_url")
        raw_more_fields = data_payload.get("more_fields") or data_payload.get("moreFields")
        more_fields = dict(raw_more_fields) if isinstance(raw_more_fields, dict) else {}

        if not more_fields and media_url:
            ext = Path(str(media_url).split("?")[0]).suffix.lower().lstrip(".")
            meta = data_payload.get("file_metadata") or {}
            filename = data_payload.get("media_filename") or Path(str(media_url)).name
            if ext in ("mp4", "webm", "mov", "avi", "mkv"):
                more_fields["video"] = {
                    "type": "video",
                    "url": media_url,
                    "urls": [media_url],
                    "items": [{
                        "url": media_url,
                        "filename": filename,
                        "size_bytes": meta.get("size_bytes"),
                        "mime": meta.get("mime_type") or "video/mp4",
                        "duration": meta.get("duration"),
                        "duration_ms": meta.get("duration_ms"),
                        "width": meta.get("width"),
                        "height": meta.get("height"),
                    }],
                }
            elif ext in ("mp3", "wav", "ogg", "m4a", "aac", "flac"):
                more_fields["audio"] = {
                    "type": "audio",
                    "url": media_url,
                    "urls": [media_url],
                    "items": [{
                        "url": media_url,
                        "filename": filename,
                        "size_bytes": meta.get("size_bytes"),
                        "mime": meta.get("mime_type") or "audio/mpeg",
                        "duration": meta.get("duration"),
                        "duration_ms": meta.get("duration_ms"),
                    }],
                }
            elif ext == "json":
                more_fields["json_data"] = {
                    "type": "json",
                    "url": media_url,
                }
            else:
                more_fields["image"] = {
                    "type": "image",
                    "url": media_url,
                    "urls": [media_url],
                    "items": [{
                        "url": media_url,
                        "filename": filename,
                        "size_bytes": meta.get("size_bytes"),
                        "mime": meta.get("mime_type") or "image/png",
                        "width": meta.get("width"),
                        "height": meta.get("height"),
                    }],
                }

        asset_create = AssetCreate(
            name=str(name).strip(),
            description=data_payload.get("description", ""),
            category_id=str(cat_id),
            sub_category_id=str(sub_id),
            thumbnail_url=data_payload.get("thumbnail_url") or media_url,
            more_fields=more_fields,
        )
        created_record = await create_asset(db, asset_create)

    elif payload_type == "asset_update":
        source_asset_id = data_payload.get("source_asset_id") or data_payload.get("asset_id")
        if not source_asset_id:
            raise ValidationError("Asset update proposal is missing source_asset_id.")
        central_asset = await get_asset(db, asset_id=str(source_asset_id))
        proposed = dict(data_payload.get("proposed") or {})
        changed = list(data_payload.get("changed_fields") or proposed.keys())
        if not proposed:
            raise ValidationError("Asset update proposal has no proposed changes.")

        # Promote any app-override uploaded files into the central asset folder cleanly
        cat_doc = await db[CATEGORIES].find_one({"_id": to_object_id(central_asset["category_id"])})
        sub_doc = await db[SUBCATEGORIES].find_one({"_id": to_object_id(central_asset["sub_category_id"])})
        cat_folder = (
            (cat_doc.get("folder_name") or slugify(cat_doc.get("name", "")))
            if cat_doc
            else "category"
        )
        sub_folder = (
            (sub_doc.get("folder_name") or slugify(sub_doc.get("name", "")))
            if sub_doc
            else "subcategory"
        )
        target_name = (
            str(proposed.get("name") or central_asset.get("name") or "").strip()
            if "name" in changed
            else central_asset.get("name")
        )
        target_asset_folder = (
            central_asset.get("folder_name") or slugify(str(central_asset.get("name") or "")) or "asset"
        )
        if "name" in changed and target_name:
            target_asset_folder = slugify(target_name) or target_asset_folder
        # Wait to copy into existing central asset folder before update_asset potentially renames it
        copy_asset_folder = (
            central_asset.get("folder_name") or slugify(str(central_asset.get("name") or "")) or "asset"
        )
        dest_dir = get_asset_dir(cat_folder, sub_folder, copy_asset_folder)

        def _promote_override_url(raw_url: Any) -> Any:
            if not isinstance(raw_url, str) or "/static/central_data/instance_overrides/" not in raw_url:
                return raw_url
            rel = raw_url.split("/static/central_data/", 1)[1].split("?", 1)[0]
            src_path = CENTRAL_DATA_DIR / rel
            if not src_path.exists() or not src_path.is_file():
                return raw_url
            dest_dir.mkdir(parents=True, exist_ok=True)
            # Strip 16-hex hash prefix from override filename when no collision in central folder
            clean_fname = re.sub(r"^[0-9a-f]{16}_", "", src_path.name) or src_path.name
            dest_path = dest_dir / clean_fname
            if dest_path.exists():
                clean_fname = src_path.name
                dest_path = dest_dir / clean_fname
            if not dest_path.exists():
                shutil.copy2(src_path, dest_path)
            # Also copy companion thumb_<stem>.webp if generated in same override dir
            companion_thumb = src_path.parent / f"thumb_{src_path.stem}.webp"
            if companion_thumb.exists() and companion_thumb.is_file():
                comp_dest = dest_dir / f"thumb_{Path(clean_fname).stem}.webp"
                if not comp_dest.exists():
                    shutil.copy2(companion_thumb, comp_dest)
            promoted_url = build_central_static_url(
                "", cat_folder, sub_folder, clean_fname, asset_folder=copy_asset_folder
            )
            return with_content_version(promoted_url, dest_path.read_bytes())

        def _promote_more_fields(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {
                    k: (_promote_override_url(v) if k in ("url", "imageUrl", "image_url") else _promote_more_fields(v))
                    for k, v in obj.items()
                }
            if isinstance(obj, list):
                return [_promote_more_fields(item) for item in obj]
            if isinstance(obj, str):
                return _promote_override_url(obj)
            return obj

        upd_kwargs: dict[str, Any] = {}
        if "name" in changed and proposed.get("name") and str(proposed["name"]).strip():
            upd_kwargs["name"] = str(proposed["name"]).strip()
        if "description" in changed:
            upd_kwargs["description"] = str(proposed.get("description") or "")
        if "thumbnail_url" in changed:
            upd_kwargs["thumbnail_url"] = _promote_override_url(proposed.get("thumbnail_url"))
        if "more_fields" in changed and isinstance(proposed.get("more_fields"), dict):
            upd_kwargs["more_fields"] = _promote_more_fields(proposed["more_fields"])

        created_record = await update_asset(
            db,
            asset_id=str(source_asset_id),
            data=AssetUpdate(**upd_kwargs),
        )

        # Clear redundant matching overrides on originating instance asset so future central updates propagate cleanly
        inst_id = data_payload.get("app_instance_id")
        inst_asset_id = data_payload.get("instance_asset_id") or data_payload.get("source_asset_id")
        if inst_id and inst_asset_id and changed:
            try:
                clear_map = {
                    k: None
                    for k in changed
                    if k in {"name", "description", "thumbnail_url", "more_fields"}
                }
                if clear_map:
                    await update_item_settings_and_overrides(
                        db,
                        app_instance_id=str(inst_id),
                        item_type="asset",
                        item_id=str(inst_asset_id),
                        overrides=clear_map,
                    )
            except Exception:
                pass

    else:
        raise ValidationError(f"Unsupported payload type: '{payload_type}'")

    # Mark proposal as applied and update payload with chosen category/subcategory
    update_doc: dict[str, Any] = {
        "status": "applied",
        "applied_at": utc_now(),
        "updated_at": utc_now(),
    }
    if payload_type == "asset":
        update_doc["data_payload.category_id"] = str(cat_id)
        update_doc["data_payload.sub_category_id"] = str(sub_id)
    elif payload_type == "subcategory":
        update_doc["data_payload.category_id"] = str(cat_id)
    elif payload_type == "category":
        update_doc["data_payload.super_category_id"] = sup_id or None

    await db[MESSAGES].update_one(
        {"_id": msg_oid},
        {"$set": update_doc},
    )

    return {
        "success": True,
        "message": f"Proposal successfully applied to central {payload_type} library.",
        "created_record": created_record,
    }


async def dismiss_message_proposal(
    db: AsyncIOMotorDatabase,
    message_id: str,
    status: str = "kept_app_only",
) -> dict[str, Any]:
    """Dismiss a manager proposal (e.g. keep asset changes at app level only without modifying Central Data)."""
    msg_oid = to_object_id(message_id)
    msg = await db[MESSAGES].find_one({"_id": msg_oid})
    if not msg:
        raise NotFoundError("Message not found")

    now = utc_now()
    await db[MESSAGES].update_one(
        {"_id": msg_oid},
        {"$set": {"status": status, "reviewed_at": now, "updated_at": now}},
    )
    return {"success": True, "status": status}


# =========================================================================
# 3. Access Request Queue
# =========================================================================

async def list_access_requests(
    db: AsyncIOMotorDatabase, status: str | None = None
) -> list[dict[str, Any]]:
    """List all structured access requests and instance creation requests."""
    query: dict[str, Any] = {}
    if status and status != "all":
        query["status"] = status

    cursor = db[APP_INSTANCE_ACCESS_REQUESTS].find(query).sort("created_at", -1)
    docs = await cursor.to_list(length=1000)
    serialized = serialize_mongo_docs(docs)

    for r in serialized:
        r["request_type"] = r.get("request_type", "access")
        # Requesting manager
        req_m_id = r.get("requesting_manager_id") or r.get("manager_id")
        m_oid = to_object_id(req_m_id) if req_m_id else None
        mgr = await db[MANAGERS].find_one({"_id": m_oid}, {"username": 1, "email": 1}) if m_oid else None
        r["manager_username"] = mgr["username"] if mgr else "Unknown Manager"
        r["manager_email"] = mgr.get("email") if mgr else None

        if r["request_type"] == "create_instance":
            r["app_instance_name"] = r.get("requested_app_name", "Untitled App")
            r["app_package_name"] = r.get("requested_package_name")
            if r.get("created_instance_id"):
                r["target_instance_id"] = str(r["created_instance_id"])
            elif r.get("app_instance_id"):
                r["target_instance_id"] = str(r["app_instance_id"])
            else:
                r["target_instance_id"] = None
        else:
            # App instance
            inst_oid = to_object_id(r.get("app_instance_id"))
            inst = await db[APP_INSTANCES].find_one({"_id": inst_oid}, {"name": 1, "package_name": 1}) if inst_oid else None
            r["app_instance_name"] = inst["name"] if inst else "Unknown App"
            r["app_package_name"] = inst.get("package_name") if inst else None
            r["target_instance_id"] = str(r.get("app_instance_id", ""))

    return serialized


async def approve_access_request(
    db: AsyncIOMotorDatabase, request_id: str, admin_id: str | None = None
) -> dict[str, Any]:
    """Approve request: create app instance (if creation request) or grant access, and update status."""
    r_oid = to_object_id(request_id)
    req = await db[APP_INSTANCE_ACCESS_REQUESTS].find_one({"_id": r_oid})
    if not req:
        raise NotFoundError("Access request not found")

    manager_id = str(req.get("requesting_manager_id") or req.get("manager_id"))
    req_type = req.get("request_type", "access")
    now = utc_now()

    if req_type == "create_instance":
        app_name = req.get("requested_app_name", "Untitled App").strip()
        pkg_name = req.get("requested_package_name")
        if pkg_name:
            pkg_name = pkg_name.strip()

        # Check if instance already exists (e.g. created previously)
        existing = await db[APP_INSTANCES].find_one({"name": app_name})
        if existing:
            instance_id = str(existing["_id"])
        else:
            created_inst = await create_app_instance(
                db,
                AppInstanceCreate(
                    name=app_name,
                    package_name=pkg_name,
                    owner_id=manager_id,
                ),
            )
            instance_id = str(created_inst["id"])

        # Grant access to manager explicitly in APP_INSTANCE_ACCESS
        try:
            await grant_instance_access(db, manager_id=manager_id, app_instance_id=instance_id, admin_id=admin_id)
        except ConflictError:
            pass

        # Update request status
        await db[APP_INSTANCE_ACCESS_REQUESTS].update_one(
            {"_id": r_oid},
            {
                "$set": {
                    "status": "approved",
                    "created_instance_id": to_object_id(instance_id),
                    "app_instance_id": to_object_id(instance_id),
                    "reviewed_by": to_object_id(admin_id) if admin_id else None,
                    "reviewed_at": now,
                    "updated_at": now,
                }
            },
        )

        # Notify manager via message in thread
        m_oid = to_object_id(manager_id)
        notification_msg = {
            "manager_id": m_oid,
            "sender_role": "admin",
            "sender_id": to_object_id(admin_id) if admin_id else None,
            "sender_name": "System Administrator",
            "subject": f"App Instance Created: {app_name}",
            "content": f"Your request to create App Instance '{app_name}' has been approved by the Admin team! The application instance was provisioned and access granted to your account.",
            "payload_type": None,
            "data_payload": None,
            "status": "unread",
            "created_at": now,
            "updated_at": now,
        }
        await db[MESSAGES].insert_one(notification_msg)
        await db[MANAGERS].update_one(
            {"_id": m_oid},
            {"$set": {"has_active_thread": True, "updated_at": now}},
        )

        return {"success": True, "message": f"App Instance '{app_name}' created and granted to manager."}

    else:
        instance_id = str(req["app_instance_id"])

        # Grant access
        await grant_instance_access(db, manager_id=manager_id, app_instance_id=instance_id, admin_id=admin_id)

        # Update request status
        await db[APP_INSTANCE_ACCESS_REQUESTS].update_one(
            {"_id": r_oid},
            {
                "$set": {
                    "status": "approved",
                    "reviewed_by": to_object_id(admin_id) if admin_id else None,
                    "reviewed_at": now,
                    "updated_at": now,
                }
            },
        )

        # Notify manager
        m_oid = to_object_id(manager_id)
        inst = await db[APP_INSTANCES].find_one({"_id": to_object_id(instance_id)})
        inst_name = inst.get("name", "the requested app") if inst else "the requested app"
        notification_msg = {
            "manager_id": m_oid,
            "sender_role": "admin",
            "sender_id": to_object_id(admin_id) if admin_id else None,
            "sender_name": "System Administrator",
            "subject": f"Access Request Approved: {inst_name}",
            "content": f"Your access request for application '{inst_name}' has been approved by an administrator. You can now manage its content from your portal.",
            "payload_type": None,
            "data_payload": None,
            "status": "unread",
            "created_at": now,
            "updated_at": now,
        }
        await db[MESSAGES].insert_one(notification_msg)
        await db[MANAGERS].update_one(
            {"_id": m_oid},
            {"$set": {"has_active_thread": True, "updated_at": now}},
        )

        return {"success": True, "message": "Access request approved and granted."}


async def deny_access_request(
    db: AsyncIOMotorDatabase, request_id: str, admin_id: str | None = None, reason: str | None = None
) -> dict[str, Any]:
    """Deny an access or creation request."""
    r_oid = to_object_id(request_id)
    req = await db[APP_INSTANCE_ACCESS_REQUESTS].find_one({"_id": r_oid})
    if not req:
        raise NotFoundError("Access request not found")

    now = utc_now()
    update_doc: dict[str, Any] = {
        "status": "denied",
        "reviewed_by": to_object_id(admin_id) if admin_id else None,
        "reviewed_at": now,
        "updated_at": now,
    }
    if reason:
        update_doc["rejection_reason"] = reason.strip()

    await db[APP_INSTANCE_ACCESS_REQUESTS].update_one(
        {"_id": r_oid},
        {"$set": update_doc},
    )

    # Notify manager
    manager_id = str(req.get("requesting_manager_id") or req.get("manager_id"))
    req_type = req.get("request_type", "access")
    if req_type == "create_instance":
        app_label = f"App Instance creation '{req.get('requested_app_name', 'Untitled')}'"
    else:
        inst_oid = to_object_id(req.get("app_instance_id"))
        inst = await db[APP_INSTANCES].find_one({"_id": inst_oid}) if inst_oid else None
        app_label = f"access request for '{inst.get('name', 'App')}'" if inst else "application access request"

    reason_text = f" Reason: {reason.strip()}" if reason and reason.strip() else ""
    m_oid = to_object_id(manager_id)
    notification_msg = {
        "manager_id": m_oid,
        "sender_role": "admin",
        "sender_id": to_object_id(admin_id) if admin_id else None,
        "sender_name": "System Administrator",
        "subject": f"Request Denied: {app_label}",
        "content": f"Your {app_label} was denied by the Admin team.{reason_text}",
        "payload_type": None,
        "data_payload": None,
        "status": "unread",
        "created_at": now,
        "updated_at": now,
    }
    await db[MESSAGES].insert_one(notification_msg)
    await db[MANAGERS].update_one(
        {"_id": m_oid},
        {"$set": {"has_active_thread": True, "updated_at": now}},
    )

    return {"success": True, "message": "Access request denied."}


# =========================================================================
# 4. Admin Team Cross-Communication (Admin ↔ Admin Direct Chat)
# =========================================================================

async def list_admin_conversations(
    db: AsyncIOMotorDatabase, current_admin_id: str
) -> list[dict[str, Any]]:
    """List all other administrators and their direct message threads with current admin."""
    curr_oid = to_object_id(current_admin_id)

    # Fetch all other active admins
    cursor = db[ADMIN_USERS].find({
        "_id": {"$nin": [curr_oid, str(curr_oid)]},
        "is_active": {"$ne": False},
    })
    other_admins = await cursor.to_list(length=200)

    conversations: list[dict[str, Any]] = []

    for admin in other_admins:
        other_oid = admin["_id"]

        # Fetch last message between curr_admin and other_admin
        last_msg = await db[MESSAGES].find_one(
            {
                "channel_type": "admin_direct",
                "$or": [
                    {
                        "sender_id": {"$in": [curr_oid, str(curr_oid)]},
                        "recipient_id": {"$in": [other_oid, str(other_oid)]},
                    },
                    {
                        "sender_id": {"$in": [other_oid, str(other_oid)]},
                        "recipient_id": {"$in": [curr_oid, str(curr_oid)]},
                    },
                ],
            },
            sort=[("created_at", -1)],
        )

        # Count unread messages sent by other_admin to curr_admin
        unread_count = await db[MESSAGES].count_documents(
            {
                "channel_type": "admin_direct",
                "sender_id": {"$in": [other_oid, str(other_oid)]},
                "recipient_id": {"$in": [curr_oid, str(curr_oid)]},
                "status": "unread",
            }
        )

        name = admin.get("full_name") or admin.get("display_name") or admin.get("username") or "Admin"
        initial = (name or "A")[:1].upper()

        conversations.append(
            {
                "admin_id": str(admin["_id"]),
                "username": admin.get("username"),
                "display_name": name,
                "email": admin.get("email"),
                "profile_picture": admin.get("profile_picture"),
                "initial": initial,
                "unread_count": unread_count,
                "last_message": serialize_mongo_doc(last_msg) if last_msg else None,
            }
        )

    # Sort: conversations with messages first (most recent first), then alphabetically
    def sort_key(conv: dict[str, Any]):
        lm = conv.get("last_message")
        if lm and lm.get("created_at"):
            ts = lm["created_at"]
            if isinstance(ts, datetime):
                return (1, ts.timestamp())
            elif isinstance(ts, str):
                try:
                    return (1, datetime.fromisoformat(ts).timestamp())
                except Exception:
                    return (1, 0)
            return (1, 0)
        return (0, 0)

    conversations.sort(key=sort_key, reverse=True)
    return conversations


async def get_admin_direct_messages(
    db: AsyncIOMotorDatabase, current_admin_id: str, other_admin_id: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Retrieve direct message history between current admin and another admin, marking incoming as read."""
    curr_oid = to_object_id(current_admin_id)
    other_oid = to_object_id(other_admin_id)

    other_admin = await db[ADMIN_USERS].find_one({"_id": other_oid})
    if not other_admin:
        raise NotFoundError("Administrator account not found.")

    # Mark incoming unread messages as read
    await db[MESSAGES].update_many(
        {
            "channel_type": "admin_direct",
            "sender_id": {"$in": [other_oid, str(other_oid)]},
            "recipient_id": {"$in": [curr_oid, str(curr_oid)]},
            "status": "unread",
        },
        {"$set": {"status": "read", "updated_at": utc_now()}},
    )

    cursor = db[MESSAGES].find(
        {
            "channel_type": "admin_direct",
            "$or": [
                {
                    "sender_id": {"$in": [curr_oid, str(curr_oid)]},
                    "recipient_id": {"$in": [other_oid, str(other_oid)]},
                },
                {
                    "sender_id": {"$in": [other_oid, str(other_oid)]},
                    "recipient_id": {"$in": [curr_oid, str(curr_oid)]},
                },
            ],
        }
    ).sort("created_at", 1)

    docs = await cursor.to_list(length=1000)

    name = other_admin.get("full_name") or other_admin.get("display_name") or other_admin.get("username") or "Admin"
    other_admin_data = serialize_mongo_doc(other_admin)
    other_admin_data["display_name"] = name
    other_admin_data["initial"] = (name or "A")[:1].upper()

    return other_admin_data, serialize_mongo_docs(docs)  # type: ignore


async def send_admin_direct_message(
    db: AsyncIOMotorDatabase,
    sender_id: str,
    sender_name: str,
    recipient_id: str,
    content: str,
) -> dict[str, Any]:
    """Send a direct message from one admin to another admin."""
    clean_content = (content or "").strip()
    if not clean_content:
        raise ValidationError("Message content cannot be empty.")

    s_oid = to_object_id(sender_id)
    r_oid = to_object_id(recipient_id)

    recipient = await db[ADMIN_USERS].find_one({"_id": r_oid})
    if not recipient:
        raise NotFoundError("Recipient administrator account not found.")

    recipient_name = recipient.get("full_name") or recipient.get("display_name") or recipient.get("username") or "Admin"
    now = utc_now()

    doc: dict[str, Any] = {
        "channel_type": "admin_direct",
        "sender_id": s_oid,
        "recipient_id": r_oid,
        "sender_name": sender_name or "Administrator",
        "recipient_name": recipient_name,
        "sender_role": "admin",
        "recipient_role": "admin",
        "content": clean_content,
        "payload_type": None,
        "data_payload": None,
        "status": "unread",
        "created_at": now,
        "updated_at": now,
    }

    res = await db[MESSAGES].insert_one(doc)
    doc["_id"] = res.inserted_id
    return serialize_mongo_doc(doc)  # type: ignore


async def clear_admin_direct_conversation(
    db: AsyncIOMotorDatabase, current_admin_id: str, other_admin_id: str
) -> dict[str, Any]:
    """Permanently delete all direct messages between two administrators."""
    curr_oid = to_object_id(current_admin_id)
    other_oid = to_object_id(other_admin_id)

    res = await db[MESSAGES].delete_many(
        {
            "channel_type": "admin_direct",
            "$or": [
                {
                    "sender_id": {"$in": [curr_oid, str(curr_oid)]},
                    "recipient_id": {"$in": [other_oid, str(other_oid)]},
                },
                {
                    "sender_id": {"$in": [other_oid, str(other_oid)]},
                    "recipient_id": {"$in": [curr_oid, str(curr_oid)]},
                },
            ],
        }
    )
    return {"success": True, "deleted_count": res.deleted_count}
