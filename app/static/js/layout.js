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

    function closeMenu() {
        const menu = document.getElementById('actions-menu');
        if (!menu || menu.classList.contains('hidden')) return;
        menu.classList.add('hidden');
        document.getElementById('actions-menu-btn')?.setAttribute('aria-expanded', 'false');
    }
    function toggleMenu() {
        const menu = document.getElementById('actions-menu');
        if (!menu) return;
        const open = menu.classList.toggle('hidden') === false;
        document.getElementById('actions-menu-btn')?.setAttribute('aria-expanded', String(open));
    }

    function init() {
        apply();
        document.getElementById('sidebar-toggle')?.addEventListener('click', () => toggle('sidebar'));
        document.getElementById('sidebar-collapse')?.addEventListener('click', () => toggle('sidebar'));
        document.getElementById('inspector-toggle')?.addEventListener('click', () => toggle('inspector'));
        document.getElementById('actions-menu-btn')?.addEventListener('click', event => {
            event.stopPropagation();
            toggleMenu();
        });
        document.getElementById('actions-menu')?.addEventListener('click', event => {
            const row = event.target.closest('.action-row');
            if (!row) return;
            const btn = row.querySelector('button');
            // Клик по подписи = клик по исходной кнопке (все обработчики остались на ней).
            if (btn && event.target !== btn && !btn.disabled) btn.click();
            closeMenu();
        });
        document.addEventListener('click', event => {
            if (!event.target.closest('.actions-dropdown')) closeMenu();
        });
        document.addEventListener('keydown', event => { if (event.key === 'Escape') closeMenu(); });
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
