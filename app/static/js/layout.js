// Раскладка дашборда: сворачиваемые панели и меню «Действия». Состояние — в localStorage.
(() => {
    const KEYS = {sidebar: 'orchestra_sidebar_collapsed', inspector: 'orchestra_inspector_collapsed'};
    const read = key => {
        let value = null;
        try { value = localStorage.getItem(key); } catch {}
        if (value === null) return key === KEYS.sidebar && window.innerWidth < 1200;  // narrow screens: chat first
        return value === '1';
    };
    const write = (key, on) => { try { localStorage.setItem(key, on ? '1' : '0'); } catch {} };
    const body = document.body;
    const mobile = window.matchMedia('(max-width: 768px)');

    function placeMobileControls() {
        const strip = document.getElementById('top-strip');
        const themes = document.getElementById('mobile-themes');
        if (!strip || !themes) return;
        // The ambient picker loads asynchronously. Move the original controls with their handlers.
        for (const id of ['ambient-theme-btn', 'theme-toggle']) {
            const button = document.getElementById(id);
            if (!button) continue;
            if (mobile.matches) themes.appendChild(button);
            else strip.insertBefore(button, document.getElementById('inspector-toggle'));
        }
    }

    // Opening the keyboard in mobile Chrome can resize only the visual viewport.
    // Leave pinch zoom and desktop window sizing to the browser.
    function fitKeyboard() {
        const view = window.visualViewport;
        if (mobile.matches && view?.scale === 1 && view.height < window.innerHeight) {
            body.style.setProperty('--keyboard-height', (window.innerHeight - view.height) + 'px');
        } else {
            body.style.removeProperty('--keyboard-height');
        }
    }

    let selectQuotaTab;
    function showPanel(name) {
        closeMenus();
        window.QuotaPanel?.closePopover?.();
        document.getElementById('usage-popover')?.remove();
        const previous = body.dataset.mobilePanel;
        if (previous === 'mobile-quotas') selectQuotaTab?.('quotas');
        toggleMobileInfoPanel(Boolean(name), name);
        document.querySelector('.chat-column').inert = Boolean(name);
        document.getElementById('top-strip').inert = Boolean(name);
        if (name) {
            document.getElementById(name).querySelector('[data-close-panel]').focus({preventScroll: true});
        } else if (previous && mobile.matches) {
            document.querySelector(`#top-strip [aria-controls="${previous}"]`)?.focus({preventScroll: true});
        }
    }

    function syncLayout() {
        if (mobile.matches || body.dataset.mobilePanel) showPanel(null);
        fitKeyboard();
        placeMobileControls();
        if (!mobile.matches) apply();
    }

    function apply() {
        const sidebar = read(KEYS.sidebar);
        const inspector = read(KEYS.inspector);
        body.classList.toggle('sidebar-collapsed', sidebar);
        body.classList.toggle('inspector-collapsed', inspector);
        document.getElementById('sidebar-toggle')?.setAttribute('aria-expanded', String(!sidebar));
        document.getElementById('inspector-toggle')?.setAttribute('aria-expanded', String(!inspector));
    }
    function toggle(name) {
        if (mobile.matches) {
            const panel = document.getElementById(name + '-toggle').getAttribute('aria-controls');
            showPanel(body.dataset.mobilePanel === panel ? null : panel);
            return;
        }
        write(KEYS[name], !read(KEYS[name]));
        apply();
    }

    // Fixed-position popovers: never clipped by an ancestor's overflow, always inside the viewport.
    function placeFixed(menu, anchor, align) {
        const rect = anchor.getBoundingClientRect();
        const width = menu.offsetWidth;
        const height = menu.offsetHeight;
        let left = align === 'left' ? rect.left : rect.right - width;
        left = Math.max(8, Math.min(left, window.innerWidth - width - 8));
        let top = rect.bottom + 6;
        if (align === 'left' && top + height > window.innerHeight - 8) top = Math.max(8, rect.top - height - 6);
        menu.style.left = `${left}px`;
        menu.style.top = `${top}px`;
        menu.style.maxHeight = `${window.innerHeight - 16}px`;
    }
    const MENUS = [
        {menu: 'actions-menu', btn: 'actions-menu-btn', align: 'right', scope: '.actions-dropdown'},
        {menu: 'settings-menu', btn: 'settings-btn', align: 'left', scope: '#sidebar-controls'},
    ];
    function closeMenus(except) {
        MENUS.forEach(def => {
            if (def.menu === except) return;
            const menu = document.getElementById(def.menu);
            if (!menu || menu.classList.contains('hidden')) return;
            menu.classList.add('hidden');
            document.getElementById(def.btn)?.setAttribute('aria-expanded', 'false');
        });
    }
    function toggleMenu(def) {
        const menu = document.getElementById(def.menu);
        const btn = document.getElementById(def.btn);
        if (!menu || !btn) return;
        closeMenus(def.menu);
        const open = menu.classList.toggle('hidden') === false;
        btn.setAttribute('aria-expanded', String(open));
        if (open) placeFixed(menu, btn, def.align);
    }
    function repositionMenus() {
        MENUS.forEach(def => {
            const menu = document.getElementById(def.menu);
            const btn = document.getElementById(def.btn);
            if (menu && btn && !menu.classList.contains('hidden')) placeFixed(menu, btn, def.align);
        });
    }

    function init() {
        const tabs = document.querySelector('#mobile-quotas .usage-view-tabs');
        if (tabs) selectQuotaTab = _initUsageTabs(tabs, document.getElementById('usage-bar'),
            document.getElementById('mobile-hub-usage'));
        syncLayout();
        mobile.addEventListener('change', syncLayout);
        window.visualViewport?.addEventListener('resize', fitKeyboard);
        window.addEventListener('orchestra:ambient-theme-change', placeMobileControls, {once: true});
        document.getElementById('mobile-info-open')?.addEventListener('click', () => toggle('inspector'));
        document.getElementById('mobile-quotas-open')?.addEventListener('click', () => showPanel('mobile-quotas'));
        document.getElementById('mobile-settings')?.addEventListener('click', event => {
            event.stopPropagation();
            showPanel('orch-sidebar');
            document.getElementById('settings-btn').click();
        });
        document.addEventListener('click', event => {
            if (!body.dataset.mobilePanel) return;
            if (event.target.closest('[data-close-menu]')) closeMenus();
            if (event.target.closest('[data-close-panel], #mobile-info-backdrop, #orch-tabs .orch-tab, #agent-list .agent-item')) {
                showPanel(null);
            }
        });
        document.getElementById('sidebar-toggle')?.addEventListener('click', () => toggle('sidebar'));
        document.getElementById('sidebar-collapse')?.addEventListener('click', () => toggle('sidebar'));
        document.getElementById('inspector-toggle')?.addEventListener('click', () => toggle('inspector'));
        MENUS.forEach(def => {
            document.getElementById(def.btn)?.addEventListener('click', event => {
                event.stopPropagation();
                toggleMenu(def);
            });
        });
        document.getElementById('actions-menu')?.addEventListener('click', event => {
            const row = event.target.closest('.action-row');
            if (!row) return;
            const btn = row.querySelector('button');
            // Клик по подписи = клик по исходной кнопке (все обработчики остались на ней).
            if (btn && event.target !== btn && !btn.disabled) btn.click();
            closeMenus();
        });
        document.getElementById('settings-menu')?.addEventListener('click', event => {
            const row = event.target.closest('.settings-row[data-proxy]');
            if (!row) return;
            const btn = document.getElementById(row.dataset.proxy);
            // Клик по подписи строки = клик по её кнопке; чужие клики внутри меню его не закрывают.
            if (btn && !btn.contains(event.target) && !btn.disabled) btn.click();
            if (!row.dataset.keepOpen) closeMenus();
        });
        document.addEventListener('click', event => {
            if (!event.target.closest('.actions-dropdown, #actions-menu, #settings-menu, #settings-btn')) closeMenus();
        });
        document.addEventListener('keydown', event => {
            if (event.key !== 'Escape') return;
            closeMenus();
            if (body.dataset.mobilePanel) showPanel(null);
        });
        window.addEventListener('resize', repositionMenus);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
