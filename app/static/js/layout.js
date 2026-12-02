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

    function apply() {
        const sidebar = read(KEYS.sidebar);
        const inspector = read(KEYS.inspector);
        body.classList.toggle('sidebar-collapsed', sidebar);
        body.classList.toggle('inspector-collapsed', inspector);
        document.getElementById('sidebar-toggle')?.setAttribute('aria-expanded', String(!sidebar));
        document.getElementById('inspector-toggle')?.setAttribute('aria-expanded', String(!inspector));
    }
    function toggle(name) {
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
        apply();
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
        document.addEventListener('keydown', event => { if (event.key === 'Escape') closeMenus(); });
        window.addEventListener('resize', repositionMenus);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
