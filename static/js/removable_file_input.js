(() => {
    const selector = 'input[type="file"][data-removable-file]';
    const mounted = new WeakMap();

    function mount(input) {
        if (mounted.has(input)) return;
        const controls = document.createElement(input.multiple ? 'ul' : 'span');
        controls.className = 'file-removal-controls';
        (input.closest('label') || input).after(controls);

        let submitting = false;

        function render() {
            controls.replaceChildren();
            const files = Array.from(input.files);
            files.forEach((file, index) => {
                const remove = document.createElement('button');
                remove.type = 'button';
                remove.className = 'button secondary';
                remove.textContent = 'Quitar';
                remove.setAttribute('aria-label', `Quitar ${file.name}`);
                remove.disabled = input.matches(':disabled') || submitting;
                remove.addEventListener('click', () => {
                    if (input.matches(':disabled') || submitting) return;
                    if (input.multiple) {
                        const remaining = new DataTransfer();
                        files.forEach((item, position) => {
                            if (position !== index) remaining.items.add(item);
                        });
                        input.files = remaining.files;
                    } else {
                        input.value = '';
                    }
                    input.dispatchEvent(new Event('change', { bubbles: true }));
                    const nextButton = controls.querySelectorAll('button')[index];
                    (nextButton || input).focus();
                });
                if (input.multiple) {
                    const row = document.createElement('li');
                    row.append(`${file.name} `, remove);
                    controls.append(row);
                } else {
                    controls.append(remove);
                }
            });
            controls.hidden = !files.length;
        }

        input.addEventListener('change', () => {
            const names = input.dataset.fileDependentFields?.split(' ') || [];
            for (const name of names) {
                const field = input.form?.elements.namedItem(name);
                if (field instanceof HTMLInputElement) {
                    if (field.type === 'checkbox') field.checked = false;
                    else field.value = '';
                }
            }
            render();
        });
        input.form?.addEventListener('reset', () => setTimeout(render, 0));
        input.form?.addEventListener('submit', (event) => {
            queueMicrotask(() => {
                if (event.defaultPrevented) return;
                submitting = true;
                render();
            });
        });
        mounted.set(input, () => {
            submitting = false;
            render();
        });
        render();
    }

    document.querySelectorAll(selector).forEach(mount);
    new MutationObserver((changes) => {
        for (const change of changes) {
            for (const element of change.addedNodes) {
                if (!(element instanceof Element) || !element.isConnected) continue;
                if (element.matches(selector)) mount(element);
                element.querySelectorAll(selector).forEach(mount);
            }
        }
    }).observe(document.body, { childList: true, subtree: true });

    window.addEventListener('pageshow', () => {
        document.querySelectorAll(selector).forEach((input) => mounted.get(input)?.());
    });
})();
