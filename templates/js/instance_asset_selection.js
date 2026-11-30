/**
 * Asset selection for an app instance's assets page (admin + manager): table row checkboxes (.asset-checkbox)
 * and block-view card checkboxes (.asset-card-checkbox) share one selection. Swipe selection on the cards is
 * wired up in partials/instance_asset_view_toggle.html.
 */
const selectedAssetIds = new Set();

// Selects/deselects an asset in both the table row and its block-view card.
function setAssetSelected(assetId, isChecked) {
  document.querySelectorAll(`.asset-checkbox[value="${assetId}"], .asset-card-checkbox[value="${assetId}"]`).forEach(cb => {
    cb.checked = isChecked;
    const card = cb.closest('.asset-card');
    if (card) card.classList.toggle('card-selected', isChecked);
  });
  if (isChecked) {
    selectedAssetIds.add(assetId);
  } else {
    selectedAssetIds.delete(assetId);
  }
  updateAssetSelectionUI();
}

function onAssetCheckboxChange(checkbox) {
  setAssetSelected(checkbox.value, checkbox.checked);
}

function toggleSelectAllAssets(isChecked) {
  document.querySelectorAll('.asset-checkbox').forEach(cb => setAssetSelected(cb.value, isChecked));
}

function clearSelectedAssets() {
  [...selectedAssetIds].forEach(id => setAssetSelected(id, false));
}

function updateAssetSelectionUI() {
  const count = selectedAssetIds.size;
  const bar = document.getElementById('assetBulkActionsBar');
  const countSpan = document.getElementById('selectedAssetCount');
  const selectAll = document.getElementById('selectAllAssetsCheckbox');
  const allCbs = document.querySelectorAll('.asset-checkbox');

  if (countSpan) countSpan.textContent = count;
  if (bar) bar.style.display = count > 0 ? 'inline-flex' : 'none';
  if (selectAll) {
    selectAll.checked = (allCbs.length > 0 && count === allCbs.length);
    selectAll.indeterminate = (count > 0 && count < allCbs.length);
  }
}

// Blocking "working…" popup shown while an asset action runs. Native <dialog>.showModal() supplies the
// backdrop and blocks clicks; Esc is ignored so it can't be dismissed mid-request.
async function withLoading(message, fn) {
  let dlg = document.getElementById('assetLoadingDialog');
  if (!dlg) {
    dlg = document.createElement('dialog');
    dlg.id = 'assetLoadingDialog';
    dlg.className = 'asset-loading-dialog';
    dlg.innerHTML = '<div class="asset-loading-spinner" aria-hidden="true"></div><p role="status"></p>';
    dlg.addEventListener('cancel', e => e.preventDefault());
    document.body.append(dlg);
  }
  dlg.querySelector('p').textContent = message;
  if (!dlg.open) dlg.showModal();
  try {
    return await fn();
  } finally {
    dlg.close();
  }
}

function _workspacePortalBase() {
  return window.location.pathname.startsWith('/manager') ? '/manager' : '/admin';
}

function _escapeWorkspaceHtml(str) {
  if (typeof escapeHtml === 'function') return escapeHtml(str);
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

function _notifyWorkspace(message, type = 'info') {
  if (typeof showToast === 'function') showToast(message, type);
  else if (type === 'error') alert(message);
}

// Promise-based confirmation modal backed by dialogs.js showConfirmModal(), with native confirm() fallback.
function confirmWorkspaceAction({ title, bodyHtml, confirmText = 'Detach', isCritical = true, fallbackText }) {
  if (typeof showConfirmModal === 'function') {
    return new Promise(resolve => {
      let settled = false;
      const done = val => {
        if (settled) return;
        settled = true;
        resolve(val);
      };
      showConfirmModal({
        title,
        body: bodyHtml,
        confirmText,
        cancelText: 'Cancel',
        isCritical,
        onConfirm: () => done(true),
        onCancel: () => done(false),
      });
    });
  }
  return Promise.resolve(window.confirm(fallbackText || title));
}

async function detachCategoryFolder(catId, catName) {
  const safeLabel = catName ? `"${catName}"` : 'this category folder';
  const confirmed = await confirmWorkspaceAction({
    title: 'Detach Category Folder',
    bodyHtml: `Detach folder <strong>${_escapeWorkspaceHtml(safeLabel)}</strong> and all its referenced sub-folders and assets from this app instance?<br><br><span style="font-size:0.85rem; color:var(--md-sys-color-on-surface-variant);">Central library data remains untouched.</span>`,
    confirmText: 'Detach Folder',
    fallbackText: `Detach folder ${safeLabel} and all its referenced sub-folders and assets from this app instance? Central data remains untouched.`,
  });
  if (!confirmed) return;

  try {
    const res = await withLoading('Detaching category folder…', () =>
      fetch(`${_workspacePortalBase()}/instances/${instanceId}/categories/${catId}`, { method: 'DELETE' })
    );
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || 'Failed to detach category folder');
    window.location.reload();
  } catch (err) {
    _notifyWorkspace('Error detaching folder: ' + err.message, 'error');
  }
}

async function detachSubcategoryFolder(subId, subName) {
  const safeLabel = subName ? `"${subName}"` : 'this sub-folder';
  const confirmed = await confirmWorkspaceAction({
    title: 'Detach Sub-folder',
    bodyHtml: `Detach sub-folder <strong>${_escapeWorkspaceHtml(safeLabel)}</strong> and its referenced assets from this app instance?<br><br><span style="font-size:0.85rem; color:var(--md-sys-color-on-surface-variant);">Central library data remains untouched.</span>`,
    confirmText: 'Detach Sub-folder',
    fallbackText: `Detach sub-folder ${safeLabel} and its referenced assets from this app instance? Central data remains untouched.`,
  });
  if (!confirmed) return;

  try {
    const res = await withLoading('Detaching sub-folder…', () =>
      fetch(`${_workspacePortalBase()}/instances/${instanceId}/subcategories/${subId}`, { method: 'DELETE' })
    );
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || 'Failed to detach sub-folder');
    window.location.reload();
  } catch (err) {
    _notifyWorkspace('Error detaching sub-folder: ' + err.message, 'error');
  }
}

async function removeReference(assetId, assetName) {
  const labelHtml = assetName
    ? `Detach asset <strong>${_escapeWorkspaceHtml(`"${assetName}"`)}</strong> from this app instance?`
    : 'Remove this asset reference from the current app instance?';
  const confirmed = await confirmWorkspaceAction({
    title: 'Detach Asset',
    bodyHtml: `${labelHtml}<br><br><span style="font-size:0.85rem; color:var(--md-sys-color-on-surface-variant);">Central library data remains untouched.</span>`,
    confirmText: 'Detach Asset',
    fallbackText: assetName
      ? `Detach asset "${assetName}" from this app instance? Central data remains untouched.`
      : 'Remove this asset reference from the current app instance? The central asset will remain untouched.',
  });
  if (!confirmed) return;

  try {
    const res = await withLoading('Detaching asset…', () =>
      fetch(`${_workspacePortalBase()}/instances/${instanceId}/assets/${assetId}`, { method: 'DELETE' })
    );
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || 'Failed to remove asset reference');
    window.location.reload();
  } catch (err) {
    _notifyWorkspace('Error detaching asset: ' + err.message, 'error');
  }
}

async function detachSelectedFolders() {
  if (typeof selectedFolderItems === 'undefined' || selectedFolderItems.size === 0) {
    _notifyWorkspace('Please select at least one category or subcategory first.', 'error');
    return;
  }
  const categoryIds = [];
  const subcategoryIds = [];
  selectedFolderItems.forEach(item => {
    if (item.type === 'category') categoryIds.push(item.id);
    else if (item.type === 'subcategory') subcategoryIds.push(item.id);
  });

  const parts = [];
  if (categoryIds.length > 0) {
    parts.push(`${categoryIds.length} categor${categoryIds.length === 1 ? 'y' : 'ies'}`);
  }
  if (subcategoryIds.length > 0) {
    parts.push(`${subcategoryIds.length} subcategor${subcategoryIds.length === 1 ? 'y' : 'ies'}`);
  }
  const summary = parts.join(' and ');
  const total = categoryIds.length + subcategoryIds.length;
  const confirmed = await confirmWorkspaceAction({
    title: 'Detach All Selected Folders',
    bodyHtml: `Detach <strong>${total}</strong> selected item(s) (<strong>${_escapeWorkspaceHtml(summary)}</strong>) and all child assets inside them from this app instance?<br><br><span style="font-size:0.85rem; color:var(--md-sys-color-on-surface-variant);">Central library data remains untouched.</span>`,
    confirmText: `Detach All (${total})`,
    fallbackText: `Detach ${total} selected item(s) (${summary}) and their referenced child assets from this app instance? Central data remains untouched.`,
  });
  if (!confirmed) return;

  try {
    const res = await withLoading(`Detaching ${total} selected folder(s)…`, () =>
      fetch(`${_workspacePortalBase()}/instances/${instanceId}/bulk-detach`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ category_ids: categoryIds, subcategory_ids: subcategoryIds }),
      })
    );
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || 'Failed to detach selected folders');
    window.location.reload();
  } catch (err) {
    _notifyWorkspace('Error detaching selected folders: ' + err.message, 'error');
  }
}

async function detachSelectedAssets() {
  const assetIds = [...selectedAssetIds];
  if (assetIds.length === 0) {
    _notifyWorkspace('Please select at least one asset first.', 'error');
    return;
  }
  const confirmed = await confirmWorkspaceAction({
    title: 'Detach All Selected Assets',
    bodyHtml: `Detach <strong>${assetIds.length}</strong> selected asset(s) from this app instance?<br><br><span style="font-size:0.85rem; color:var(--md-sys-color-on-surface-variant);">Central library data remains untouched.</span>`,
    confirmText: `Detach All (${assetIds.length})`,
    fallbackText: `Detach ${assetIds.length} selected asset(s) from this app instance? Central data remains untouched.`,
  });
  if (!confirmed) return;

  try {
    const res = await withLoading(`Detaching ${assetIds.length} selected asset(s)…`, () =>
      fetch(`${_workspacePortalBase()}/instances/${instanceId}/bulk-detach`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ asset_ids: assetIds }),
      })
    );
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || 'Failed to detach selected assets');
    window.location.reload();
  } catch (err) {
    _notifyWorkspace('Error detaching selected assets: ' + err.message, 'error');
  }
}

// Prevent HTML5 draggable parent cards (category/subcategory folders) from hijacking pointer clicks on inner buttons/controls.
(function initDraggableCardControlGuard() {
  const CARD_SELECTOR = '.manager-cat-card, .manager-sub-card, .admin-cat-card, .admin-sub-card, .folder-card, .instance-cat-card, .instance-sub-card, [data-draggable-card]';
  const CONTROL_SELECTOR = 'button, a, input, select, label, textarea, summary, [role="button"], .instance-cat-primary-actions, .instance-cat-toolbar, .instance-sub-actions, .instance-sub-footer';
  const suppressedCards = [];
  const enabledCards = [];

  function releaseEnabledCards() {
    while (enabledCards.length > 0) {
      enabledCards.pop().draggable = false;
    }
  }

  function restoreSuppressedCards() {
    while (suppressedCards.length > 0) {
      suppressedCards.pop().draggable = true;
    }
    releaseEnabledCards();
  }

  function handlePointerDown(e) {
    releaseEnabledCards();
    const el = e.target && e.target.nodeType === 1 ? e.target : (e.target ? e.target.parentElement : null);
    if (!el || !el.closest) return;

    const nearestCard = el.closest(CARD_SELECTOR);
    const ctrl = el.closest(CONTROL_SELECTOR);
    const innerOnclick = el.closest('[onclick]');
    const hitsControl = Boolean(ctrl || (innerOnclick && innerOnclick !== nearestCard));

    if (hitsControl) {
      let cur = el;
      while (cur) {
        if (cur.draggable === true) {
          cur.draggable = false;
          if (!cur.matches || !cur.matches(CARD_SELECTOR)) {
            suppressedCards.push(cur);
          }
        }
        cur = cur.parentElement;
      }
      return;
    }

    if (nearestCard) {
      nearestCard.draggable = true;
      enabledCards.push(nearestCard);
    }
  }

  document.addEventListener('pointerdown', handlePointerDown, true);
  document.addEventListener('mousedown', handlePointerDown, true);
  document.addEventListener('pointerup', restoreSuppressedCards, true);
  document.addEventListener('mouseup', restoreSuppressedCards, true);
  document.addEventListener('pointercancel', restoreSuppressedCards, true);
  document.addEventListener('dragend', restoreSuppressedCards, true);
  window.addEventListener('blur', restoreSuppressedCards);
  document.addEventListener('dragstart', (e) => {
    const el = e.target && e.target.nodeType === 1 ? e.target : (e.target ? e.target.parentElement : null);
    if (el && el.closest && el.closest('button, a, input, select, label, textarea')) {
      e.preventDefault();
    }
  }, true);
})();

window.extractWorkspaceErrorMessage = function (data, fallbackMessage) {
  if (!data || typeof data !== 'object') return fallbackMessage;
  if (data.message) return String(data.message);
  if (data.detail) return String(data.detail);
  if (typeof data.error === 'string') return data.error;
  if (data.error && typeof data.error === 'object' && data.error.message) return String(data.error.message);
  return fallbackMessage;
};

window.submitWorkspaceReorder = async function ({
  portalBase,
  instId,
  itemType,
  orderedIds,
  start = undefined,
  pendingMessage = 'Saving sequence order...',
  successMessage = '✓ Sequence order updated',
  errorPrefix = 'Error saving order: ',
  fallbackError = 'Failed to save order',
  loadingLabel = '',
}) {
  if (!orderedIds || orderedIds.length === 0) return;
  _notifyWorkspace(pendingMessage, 'info');
  const payload = { type: itemType, ordered_ids: orderedIds };
  if (typeof start === 'number') payload.start = start;
  const doFetch = () => fetch(`${portalBase}/instances/${instId}/reorder`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  try {
    const res = (loadingLabel && typeof withLoading === 'function')
      ? await withLoading(loadingLabel, doFetch)
      : await doFetch();
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(window.extractWorkspaceErrorMessage(data, fallbackError));
    }
    _notifyWorkspace(successMessage, 'success');
  } catch (err) {
    _notifyWorkspace(errorPrefix + err.message, 'error');
  }
};

window.initDragReorderGroup = function ({
  container,
  cardSelector,
  makeDraggable = false,
  stopNestedPropagation = false,
  ignoreOriginSelector = '',
  onDragStart = null,
  onDragEnd = null,
  onReordered = null,
}) {
  if (!container) return;
  let draggedItem = null;

  container.querySelectorAll(cardSelector).forEach(card => {
    if (card.dataset.dragBound === '1') return;
    card.dataset.dragBound = '1';

    if (makeDraggable) {
      card.setAttribute('draggable', 'true');
    } else {
      card.dataset.draggableCard = '1';
      card.draggable = false;
    }

    card.addEventListener('dragstart', function (e) {
      if (ignoreOriginSelector && e.target && e.target.closest && e.target.closest(ignoreOriginSelector)) {
        return;
      }
      if (stopNestedPropagation) {
        e.stopPropagation();
      }
      draggedItem = this;
      this.style.opacity = '0.4';
      if (onDragStart) onDragStart(this);
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = 'move';
        const id = this.dataset.subId || this.dataset.catId || this.dataset.assetId || '';
        e.dataTransfer.setData('text/plain', id);
      }
    });

    card.addEventListener('dragover', function (e) {
      if (!draggedItem) return;
      if (stopNestedPropagation) {
        e.stopPropagation();
      }
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
      if (draggedItem === this) return;

      const bounding = this.getBoundingClientRect();
      const offset = bounding.y + (bounding.height / 2);
      if (e.clientY - offset > 0) {
        this.after(draggedItem);
      } else {
        this.before(draggedItem);
      }
    });

    card.addEventListener('dragend', function (e) {
      const wasDraggingThis = draggedItem === this;
      if (stopNestedPropagation && wasDraggingThis) {
        e.stopPropagation();
      }
      if (!wasDraggingThis) return;
      this.style.opacity = '1';
      if (onDragEnd) onDragEnd(this);
      draggedItem = null;
      if (onReordered) {
        onReordered(Array.from(container.querySelectorAll(cardSelector)));
      }
    });
  });
};
