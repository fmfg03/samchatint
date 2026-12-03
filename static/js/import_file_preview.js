/* A file-backed approval applies only to the exact bytes that were previewed. */
(() => {
  const selector = 'form[data-import-preview-file-sha256]';
  const initialized = new WeakSet();

  function initialize(form) {
    if (initialized.has(form)) return;
    const input = form.querySelector('input[type="file"]');
    const summary = form.querySelector('[data-import-preview-summary]');
    const decision = form.querySelector('[data-import-preview-decision]');
    const discardButton = form.querySelector('[data-import-preview-discard]');
    const status = form.querySelector('[data-import-preview-status]');
    const expectedHash = form.dataset.importPreviewFileSha256;
    let generation = 0;
    let discarded = false;
    initialized.add(form);
    if (decision) decision.disabled = true;

    function discard() {
      if (discarded) return;
      discarded = true;
      generation++;
      summary.hidden = true;
      if (decision) {
        decision.disabled = true;
        decision.hidden = true;
      }
      form.querySelectorAll('[data-import-preview-value]').forEach(control => {
        if (control.type === 'checkbox') control.checked = false;
        else control.value = '';
      });
      const retry = form.querySelector('[data-import-preview-retry]');
      if (retry) retry.hidden = false;
      status.textContent = 'Vista previa descartada. Revisa el archivo antes de confirmar.';
    }

    async function checkFile() {
      if (discarded) return;
      const file = input.files[0];
      if (!file) {
        discard();
        return;
      }
      if (!decision) {
        discard();
        return;
      }
      const current = ++generation;
      decision.disabled = true;
      const sizeLimit = Number(input.dataset.importPreviewMaxBytes);
      if (sizeLimit && file.size > sizeLimit) {
        discard();
        return;
      }
      // The server still checks the exact file when Web Crypto is unavailable.
      if (!window.crypto?.subtle) {
        decision.disabled = false;
        return;
      }
      status.textContent = 'Verificando el archivo seleccionado…';
      try {
        const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
        if (current !== generation || input.files[0] !== file) return;
        const hash = [...new Uint8Array(digest)]
          .map(byte => byte.toString(16).padStart(2, '0')).join('');
        if (hash !== expectedHash) {
          discard();
          return;
        }
        decision.disabled = false;
        status.textContent = '';
      } catch {
        if (current === generation && input.files[0] === file) discard();
      }
    }

    input.addEventListener('change', checkFile);
    discardButton.addEventListener('click', () => {
      if (input.disabled) return;
      input.value = '';
      input.dispatchEvent(new Event('change', { bubbles: true }));
      input.focus();
    });
    if (input.files.length) checkFile();
  }

  document.querySelectorAll(selector).forEach(initialize);
  const observer = new MutationObserver(records => {
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (!(node instanceof Element)) continue;
        if (node.matches(selector)) initialize(node);
        node.querySelectorAll(selector).forEach(initialize);
      }
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
})();
