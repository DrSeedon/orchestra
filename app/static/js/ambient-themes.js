/* ambient-themes.js — Subtle animated background themes for the Orchestra dashboard (V-1444).
 *
 * Pure vanilla JS + HTML5 <canvas>, zero external dependencies, 0-restart frontend module
 * loaded dynamically by app.js. Designed to stay calm, legible, and unobtrusive over
 * winter-town, winter-pines, and classic Orchestra themes.
 */
(function () {
    'use strict';

    if (window.OrchestraAmbientThemes) return;

    const STORAGE_KEY = 'orchestra_ambient_theme_v1';
    const TARGET_FPS = 28;
    const FRAME_INTERVAL_MS = 1000 / TARGET_FPS;
    const MAX_DPR = 2;

    const THEMES = [
        {
            id: 'off',
            labelRu: 'Выкл',
            labelEn: 'Off',
            descRu: 'Чистый фон без анимации',
            descEn: 'Clean static background',
        },
        {
            id: 'snow',
            labelRu: 'Снег',
            labelEn: 'Snow',
            descRu: 'Лёгкий зимний снегопад',
            descEn: 'Gentle winter snowfall',
        },
        {
            id: 'stars',
            labelRu: 'Звёздная ночь',
            labelEn: 'Starry Night',
            descRu: 'Звёзды и редкие метеоры',
            descEn: 'Twinkling stars & rare comets',
        },
        {
            id: 'forest',
            labelRu: 'Живой лес',
            labelEn: 'Living Forest',
            descRu: 'Хвоя, светлячки и птицы',
            descEn: 'Pines, fireflies & gliding birds',
        },
    ];
    const THEME_MAP = new Map(THEMES.map(t => [t.id, t]));

    function _isRu() {
        try {
            if (typeof window.orchLang === 'function') return window.orchLang() === 'ru';
        } catch {}
        return (document.documentElement?.lang || 'ru').toLowerCase().startsWith('ru');
    }

    function _themeLabel(themeId) {
        const meta = THEME_MAP.get(themeId) || THEMES[0];
        return _isRu() ? meta.labelRu : meta.labelEn;
    }

    function _themeDesc(themeId) {
        const meta = THEME_MAP.get(themeId) || THEMES[0];
        return _isRu() ? meta.descRu : meta.descEn;
    }

    function _normalizeTheme(id) {
        return THEME_MAP.has(id) ? id : 'off';
    }

    function _readSavedTheme() {
        try {
            return _normalizeTheme(localStorage.getItem(STORAGE_KEY));
        } catch {
            return 'off';
        }
    }

    function _saveTheme(id) {
        try {
            localStorage.setItem(STORAGE_KEY, id);
        } catch {}
    }

    // Inline 14x14 SVG icons matching Orchestra's theme.js style (zero emojis)
    function _iconSvg(id) {
        switch (id) {
            case 'snow':
                return '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="ambient-svg"><path d="M8 1.8V14.2M2.6 4.9L13.4 11.1M13.4 4.9L2.6 11.1M6.5 3.1L8 4.6L9.5 3.1M6.5 12.9L8 11.4L9.5 12.9"/></svg>';
            case 'stars':
                return '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="ambient-svg"><path d="M9.6 2.2A5.3 5.3 0 1 0 13.8 10.6A4.5 4.5 0 0 1 9.6 2.2Z"/><path d="M12.2 2.4V5.2M10.8 3.8H13.6" stroke-width="1.3"/></svg>';
            case 'forest':
                return '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="ambient-svg"><path d="M6.4 2.3L3.1 7.2H5.1L2.4 11.4H10.4L7.7 7.2H9.7L6.4 2.3Z"/><path d="M6.4 11.4V14"/><path d="M11.6 5.2L9.6 8.4H10.9L9.2 11.4H14L12.3 8.4H13.6L11.6 5.2Z"/><path d="M11.6 11.4V14"/></svg>';
            case 'off':
            default:
                return '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="ambient-svg"><path d="M8 2.2L9.1 5.6L12.5 6.7L9.1 7.8L8 11.2L6.9 7.8L3.5 6.7L6.9 5.6L8 2.2Z"/><path d="M12.2 10.8L12.7 12.3L14.2 12.8L12.7 13.3L12.2 14.8L11.7 13.3L10.2 12.8L11.7 12.3L12.2 10.8Z" stroke-width="1.15"/></svg>';
        }
    }

    function _offOptionIconSvg() {
        return '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="ambient-svg"><circle cx="8" cy="8" r="5.5" opacity="0.72"/><path d="M4.2 11.8L11.8 4.2"/></svg>';
    }

    // Seeded PRNG (mulberry32) for deterministic, pleasing layouts on resize
    function _makeRng(seed) {
        let a = seed >>> 0;
        return function () {
            a = (a + 0x6D2B79F5) >>> 0;
            let t = Math.imul(a ^ (a >>> 15), 1 | a);
            t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
            return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
        };
    }

    // Runtime state
    let currentTheme = 'off';
    let manualPaused = false;
    let rafId = null;
    let lastFrameTs = 0;
    let elapsedSec = 0;

    let canvas = null;
    let ctx = null;
    let viewW = 0;
    let viewH = 0;
    let viewDpr = 1;
    let resizeObserver = null;

    // UI elements
    let toggleBtn = null;
    let popoverEl = null;
    let popoverOpen = false;

    // Reduced-motion media query
    let reducedMotionMql = null;
    function _isReducedMotion() {
        try {
            if (!reducedMotionMql && typeof window.matchMedia === 'function') {
                reducedMotionMql = window.matchMedia('(prefers-reduced-motion: reduce)');
            }
            return Boolean(reducedMotionMql && reducedMotionMql.matches);
        } catch {
            return false;
        }
    }

    // Scene state caches
    let snowFlakes = [];
    let starField = [];
    let starFireflies = [];
    let shootingStar = null;
    let nextCometIn = 2.4;

    let forestStars = [];
    let forestFireflies = [];
    let forestBirds = [];
    let forestMotes = [];
    let forestCache = null;
    let forestCacheKey = '';

    // === Canvas management ===

    function _ensureCanvas() {
        if (canvas && canvas.isConnected) return canvas;
        canvas = document.getElementById('ambient-theme-canvas');
        if (!canvas) {
            canvas = document.createElement('canvas');
            canvas.id = 'ambient-theme-canvas';
            canvas.className = 'ambient-theme-canvas';
            canvas.setAttribute('aria-hidden', 'true');
            document.body.prepend(canvas);
        }
        ctx = canvas.getContext('2d', {alpha: true});
        _syncCanvasSize();
        return canvas;
    }

    function _syncCanvasSize() {
        if (!canvas || !ctx) return false;
        const w = Math.max(1, Math.round(window.innerWidth || document.documentElement.clientWidth || 1280));
        const h = Math.max(1, Math.round(window.innerHeight || document.documentElement.clientHeight || 720));
        const dpr = Math.min(window.devicePixelRatio || 1, MAX_DPR);
        const changed = (w !== viewW || h !== viewH || dpr !== viewDpr);
        viewW = w;
        viewH = h;
        viewDpr = dpr;
        const targetW = Math.round(w * dpr);
        const targetH = Math.round(h * dpr);
        if (canvas.width !== targetW || canvas.height !== targetH) {
            canvas.width = targetW;
            canvas.height = targetH;
        }
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        if (changed) {
            _rebuildSceneForTheme(currentTheme);
        }
        return changed;
    }

    // === Scene builders ===

    function _buildSnowScene() {
        const areaFactor = Math.min(1.25, Math.max(0.55, (viewW * viewH) / (1440 * 900)));
        const count = Math.round(92 * areaFactor);
        const rng = _makeRng(144401);
        const tints = [
            '236, 247, 254',
            '216, 238, 250',
            '246, 251, 255',
            '202, 232, 244',
        ];
        snowFlakes = [];
        for (let i = 0; i < count; i++) {
            const p = rng();
            // 3 depth planes: 0 = far, 1 = mid, 2 = near
            const plane = p < 0.44 ? 0 : (p < 0.84 ? 1 : 2);
            const r = plane === 0
                ? 0.95 + rng() * 0.65
                : plane === 1
                    ? 1.7 + rng() * 0.85
                    : 2.6 + rng() * 1.0;
            const alpha = plane === 0
                ? 0.16 + rng() * 0.13
                : plane === 1
                    ? 0.25 + rng() * 0.15
                    : 0.31 + rng() * 0.14;
            const vy = plane === 0
                ? 11 + rng() * 8
                : plane === 1
                    ? 20 + rng() * 11
                    : 30 + rng() * 14;
            snowFlakes.push({
                x: rng() * viewW,
                y: rng() * viewH,
                r,
                alpha,
                vy,
                vx: -5 - rng() * 7 + (plane * 2.2),
                swayAmp: (plane === 0 ? 7 : plane === 1 ? 14 : 21) * (0.7 + rng() * 0.6),
                swaySpeed: 0.35 + rng() * 0.55,
                phase: rng() * Math.PI * 2,
                crystal: plane === 2 && rng() > 0.35,
                spin: rng() * Math.PI * 2,
                spinSpeed: (rng() - 0.5) * 0.45,
                tint: tints[Math.floor(rng() * tints.length)],
            });
        }
    }

    function _buildStarsScene() {
        const areaFactor = Math.min(1.25, Math.max(0.55, (viewW * viewH) / (1440 * 900)));
        const count = Math.round(138 * areaFactor);
        const rng = _makeRng(144402);
        const palette = [
            '238, 246, 255', // cool starlight
            '186, 230, 253', // pale ice blue
            '253, 234, 178', // warm pale gold
            '221, 214, 254', // soft lavender-white
            '204, 251, 241', // whisper mint
        ];
        starField = [];
        for (let i = 0; i < count; i++) {
            // Concentrate gently in upper 82% of sky (sparser near composer at bottom)
            const yBias = Math.pow(rng(), 1.18) * 0.86;
            const tier = rng();
            const isHero = tier > 0.935;
            const r = isHero
                ? 1.75 + rng() * 0.65
                : tier > 0.62
                    ? 1.05 + rng() * 0.55
                    : 0.55 + rng() * 0.5;
            const baseAlpha = isHero
                ? 0.36 + rng() * 0.14
                : tier > 0.62
                    ? 0.22 + rng() * 0.18
                    : 0.12 + rng() * 0.15;
            starField.push({
                x: rng() * viewW,
                y: yBias * viewH,
                r,
                baseAlpha,
                twinkleSpeed: 0.5 + rng() * 1.4,
                twinkleAmp: 0.25 + rng() * 0.45,
                phase: rng() * Math.PI * 2,
                hero: isHero,
                color: palette[Math.floor(rng() * palette.length)],
            });
        }

        // Subtle dusk fireflies drifting in the lower-mid band
        const ffCount = Math.max(6, Math.round(9 * areaFactor));
        starFireflies = [];
        for (let i = 0; i < ffCount; i++) {
            const warm = rng() > 0.35;
            starFireflies.push({
                x: (0.06 + rng() * 0.88) * viewW,
                y: (0.58 + rng() * 0.34) * viewH,
                r: 1.2 + rng() * 0.85,
                vx: (rng() - 0.5) * 9,
                vy: (rng() - 0.5) * 4.5,
                phase: rng() * Math.PI * 2,
                pulseSpeed: 0.7 + rng() * 0.9,
                driftPhase: rng() * Math.PI * 2,
                color: warm ? '253, 224, 138' : '153, 246, 228',
            });
        }

        shootingStar = null;
        nextCometIn = 1.6;
    }

    function _spawnShootingStar(staticPreview = false) {
        const rng = staticPreview ? _makeRng(909) : Math.random;
        const startX = viewW * (staticPreview ? 0.64 : (0.28 + rng() * 0.58));
        const startY = viewH * (staticPreview ? 0.14 : (0.06 + rng() * 0.26));
        const angle = (staticPreview ? 2.55 : (2.35 + rng() * 0.42)); // diagonal down-left
        const speed = 290 + rng() * 170;
        return {
            x: startX,
            y: startY,
            vx: Math.cos(angle) * speed,
            vy: Math.sin(angle) * speed,
            life: staticPreview ? 0.46 : 0,
            maxLife: 1.15 + rng() * 0.35,
            tailLen: 95 + rng() * 65,
        };
    }

    // Procedural organic conifer silhouette helper (multi-tier pine boughs)
    function _drawPineTree(c, cx, baseY, height, spread, rng) {
        const tiers = Math.max(4, Math.min(8, Math.round(height / 16)));
        c.beginPath();
        // Slight organic lean
        const lean = (rng() - 0.5) * spread * 0.12;
        const tipX = cx + lean;
        const tipY = baseY - height;
        c.moveTo(tipX, tipY);

        // Right edge descending through bough tiers
        for (let i = 1; i <= tiers; i++) {
            const t = i / tiers;
            const yOut = tipY + height * (t * 0.92);
            const widthAtTier = spread * (0.18 + Math.pow(t, 0.88) * 0.82) * (0.88 + rng() * 0.24);
            const xOut = cx + lean * (1 - t) + widthAtTier;
            const yMid = tipY + height * ((t - 0.55 / tiers) * 0.92);
            const xCtrl = cx + lean * (1 - t) + widthAtTier * 0.58;
            c.quadraticCurveTo(xCtrl, yMid, xOut, yOut);
            if (i < tiers) {
                const yIn = yOut - height * (0.025 + rng() * 0.02);
                const xIn = cx + lean * (1 - t) + widthAtTier * (0.46 + rng() * 0.14);
                c.lineTo(xIn, yIn);
            }
        }
        // Bottom right base to bottom left base
        c.lineTo(cx + spread * 0.22, baseY);
        c.lineTo(cx - spread * 0.22, baseY);

        // Left edge ascending back to tip
        for (let i = tiers; i >= 1; i--) {
            const t = i / tiers;
            const yOut = tipY + height * (t * 0.92);
            const widthAtTier = spread * (0.18 + Math.pow(t, 0.88) * 0.82) * (0.88 + rng() * 0.24);
            const xOut = cx + lean * (1 - t) - widthAtTier;
            if (i < tiers) {
                const yIn = yOut - height * (0.025 + rng() * 0.02);
                const xIn = cx + lean * (1 - t) - widthAtTier * (0.46 + rng() * 0.14);
                c.lineTo(xIn, yIn);
            }
            c.lineTo(xOut, yOut);
        }
        c.closePath();
        c.fill();
    }

    function _ensureForestCache() {
        const key = `${viewW}x${viewH}@${viewDpr}`;
        if (forestCache && forestCacheKey === key) return forestCache;
        const off = document.createElement('canvas');
        off.width = Math.round(viewW * viewDpr);
        off.height = Math.round(viewH * viewDpr);
        const c = off.getContext('2d');
        c.setTransform(viewDpr, 0, 0, viewDpr, 0, 0);

        const rng = _makeRng(144403);
        const w = viewW;
        const h = viewH;

        // 1. Subtle horizon mist glow along bottom ~26%
        const mistGrad = c.createLinearGradient(0, h * 0.66, 0, h);
        mistGrad.addColorStop(0, 'rgba(20, 68, 72, 0)');
        mistGrad.addColorStop(0.55, 'rgba(24, 78, 82, 0.09)');
        mistGrad.addColorStop(0.84, 'rgba(18, 56, 62, 0.16)');
        mistGrad.addColorStop(1, 'rgba(7, 16, 20, 0.34)');
        c.fillStyle = mistGrad;
        c.fillRect(0, h * 0.66, w, h * 0.34);

        // Valley envelope: taller trees framing the left/right edges, lower valley in the center
        // so the composer & central chat stay completely clear and breathable.
        function valleyScale(nx) {
            const distFromCenter = Math.abs(nx - 0.5) * 2; // 0 at center, 1 at edges
            return 0.68 + 0.58 * Math.pow(distFromCenter, 1.4);
        }

        // 2. Distant rolling ridge silhouette
        c.beginPath();
        c.moveTo(0, h);
        const ridgeSteps = 32;
        for (let i = 0; i <= ridgeSteps; i++) {
            const nx = i / ridgeSteps;
            const ridgeH = h * (0.075 + 0.05 * valleyScale(nx))
                + Math.sin(nx * Math.PI * 3.2 + 0.6) * h * 0.015
                + Math.cos(nx * Math.PI * 6.5) * h * 0.008;
            c.lineTo(nx * w, h - ridgeH);
        }
        c.lineTo(w, h);
        c.closePath();
        c.fillStyle = 'rgba(18, 44, 52, 0.50)';
        c.fill();

        // 3. Far pine layer (soft misty teal-indigo)
        c.fillStyle = 'rgba(14, 38, 46, 0.70)';
        const farCount = Math.max(28, Math.round(w / 26));
        for (let i = 0; i < farCount; i++) {
            const nx = (i + rng() * 0.85) / farCount;
            const x = nx * w;
            const treeH = h * (0.074 + rng() * 0.056) * valleyScale(nx);
            const spread = treeH * (0.27 + rng() * 0.11);
            _drawPineTree(c, x, h + 4, treeH, spread, rng);
        }

        // Thin luminous mist ribbon separating far & mid treeline
        const ribbonGrad = c.createLinearGradient(0, h * 0.80, 0, h * 0.96);
        ribbonGrad.addColorStop(0, 'rgba(94, 234, 212, 0)');
        ribbonGrad.addColorStop(0.5, 'rgba(94, 234, 212, 0.065)');
        ribbonGrad.addColorStop(1, 'rgba(11, 24, 30, 0)');
        c.fillStyle = ribbonGrad;
        c.fillRect(0, h * 0.80, w, h * 0.16);

        // 4. Mid pine forest layer (rich dark evergreen-slate)
        c.fillStyle = 'rgba(9, 23, 29, 0.78)';
        const midCount = Math.max(22, Math.round(w / 38));
        for (let i = 0; i < midCount; i++) {
            const nx = (i + rng() * 0.9) / midCount;
            const x = nx * w;
            const treeH = h * (0.055 + rng() * 0.058) * valleyScale(nx);
            const spread = treeH * (0.30 + rng() * 0.11);
            _drawPineTree(c, x, h + 6, treeH, spread, rng);
        }

        // 5. Near foreground framing pines (mostly near left/right outer thirds + low undergrowth)
        c.fillStyle = 'rgba(6, 15, 20, 0.90)';
        const nearSpots = [0.02, 0.06, 0.11, 0.17, 0.24, 0.76, 0.83, 0.89, 0.94, 0.98];
        for (const baseNx of nearSpots) {
            const nx = Math.max(0, Math.min(1, baseNx + (rng() - 0.5) * 0.03));
            const x = nx * w;
            const treeH = h * (0.085 + rng() * 0.065) * valleyScale(nx);
            const spread = treeH * (0.31 + rng() * 0.08);
            _drawPineTree(c, x, h + 8, treeH, spread, rng);
        }
        // Subtle low ground silhouette across the very bottom 14–22px
        c.beginPath();
        c.moveTo(0, h);
        for (let i = 0; i <= 40; i++) {
            const nx = i / 40;
            const gh = 10 + 9 * valleyScale(nx) + Math.sin(nx * 23) * 3;
            c.lineTo(nx * w, h - gh);
        }
        c.lineTo(w, h);
        c.closePath();
        c.fill();

        forestCache = off;
        forestCacheKey = key;
        return off;
    }

    function _buildForestScene() {
        const areaFactor = Math.min(1.25, Math.max(0.55, (viewW * viewH) / (1440 * 900)));
        const rng = _makeRng(144404);

        // Upper-sky stars
        const starCount = Math.round(70 * areaFactor);
        forestStars = [];
        for (let i = 0; i < starCount; i++) {
            const yNorm = Math.pow(rng(), 1.15) * 0.62;
            forestStars.push({
                x: rng() * viewW,
                y: yNorm * viewH,
                r: 0.55 + rng() * 1.1,
                baseAlpha: 0.10 + rng() * 0.26,
                twinkleSpeed: 0.45 + rng() * 1.1,
                phase: rng() * Math.PI * 2,
                color: rng() > 0.25 ? '224, 242, 250' : '204, 251, 241',
            });
        }

        // Warm-gold & pale-mint fireflies hovering gently above/around the treeline
        const ffCount = Math.round(24 * areaFactor);
        forestFireflies = [];
        for (let i = 0; i < ffCount; i++) {
            const warm = rng() > 0.38;
            forestFireflies.push({
                x: (0.04 + rng() * 0.92) * viewW,
                y: (0.64 + rng() * 0.30) * viewH,
                r: 1.35 + rng() * 1.05,
                vx: (rng() - 0.5) * 11,
                vy: (rng() - 0.5) * 5,
                phase: rng() * Math.PI * 2,
                pulseSpeed: 0.85 + rng() * 1.15,
                swayPhase: rng() * Math.PI * 2,
                color: warm ? '253, 224, 128' : '94, 234, 212',
            });
        }

        // Tiny distant gliding birds / owls drifting slowly across upper sky
        const birdSpecs = [
            {nx: 0.34, ny: 0.15, dir: 1, span: 18, speed: 15, alpha: 0.38},
            {nx: 0.59, ny: 0.23, dir: -1, span: 22, speed: 18, alpha: 0.44},
            {nx: 0.47, ny: 0.33, dir: 1, span: 15, speed: 13, alpha: 0.33},
        ];
        forestBirds = birdSpecs.map((spec, i) => ({
            x: viewW * spec.nx,
            y: viewH * spec.ny,
            baseY: viewH * spec.ny,
            dir: spec.dir,
            speed: spec.speed * spec.dir,
            span: spec.span,
            wingPhase: 0.9 + i * 1.4,
            flapSpeed: 3.1 + rng() * 0.9,
            glideCycle: rng() * Math.PI * 2,
            alpha: spec.alpha,
        }));

        // Soft drifting forest pollen / mist motes
        const moteCount = Math.round(14 * areaFactor);
        forestMotes = [];
        for (let i = 0; i < moteCount; i++) {
            forestMotes.push({
                x: rng() * viewW,
                y: (0.45 + rng() * 0.48) * viewH,
                r: 0.9 + rng() * 1.1,
                vx: 3 + rng() * 5,
                vy: -2 - rng() * 3.5,
                alpha: 0.06 + rng() * 0.09,
                phase: rng() * Math.PI * 2,
            });
        }

        forestCache = null;
        forestCacheKey = '';
        _ensureForestCache();
    }

    function _rebuildSceneForTheme(themeId) {
        if (!viewW || !viewH) return;
        if (themeId === 'snow') _buildSnowScene();
        else if (themeId === 'stars') _buildStarsScene();
        else if (themeId === 'forest') _buildForestScene();
    }

    // === Frame renderers ===

    function _renderSnow(dt) {
        const w = viewW;
        const h = viewH;
        // Whisper-soft cool winter zenith glow
        const wash = ctx.createRadialGradient(w * 0.5, 0, 10, w * 0.5, 0, Math.max(w, h) * 0.75);
        wash.addColorStop(0, 'rgba(148, 197, 224, 0.055)');
        wash.addColorStop(0.55, 'rgba(56, 132, 168, 0.02)');
        wash.addColorStop(1, 'rgba(11, 18, 21, 0)');
        ctx.fillStyle = wash;
        ctx.fillRect(0, 0, w, h);

        const globalWind = Math.sin(elapsedSec * 0.28) * 6.5;

        for (let i = 0; i < snowFlakes.length; i++) {
            const f = snowFlakes[i];
            if (dt > 0) {
                f.y += f.vy * dt;
                f.x += (f.vx + globalWind * (f.r / 2.5)) * dt;
                f.phase += f.swaySpeed * dt;
                f.spin += f.spinSpeed * dt;
                if (f.y > h + 8) {
                    f.y = -6;
                    f.x = ((f.x % w) + w) % w;
                }
                if (f.x < -12) f.x = w + 10;
                else if (f.x > w + 12) f.x = -10;
            }
            const drawX = f.x + Math.sin(f.phase) * f.swayAmp;
            const drawY = f.y;

            // Soft radial snowflake glow
            const g = ctx.createRadialGradient(drawX, drawY, 0, drawX, drawY, f.r * 1.85);
            g.addColorStop(0, `rgba(${f.tint}, ${f.alpha.toFixed(3)})`);
            g.addColorStop(0.55, `rgba(${f.tint}, ${(f.alpha * 0.55).toFixed(3)})`);
            g.addColorStop(1, `rgba(${f.tint}, 0)`);
            ctx.fillStyle = g;
            ctx.beginPath();
            ctx.arc(drawX, drawY, f.r * 1.85, 0, Math.PI * 2);
            ctx.fill();

            // Subtle 6-ray crystalline glint on select near flakes
            if (f.crystal) {
                ctx.save();
                ctx.translate(drawX, drawY);
                ctx.rotate(f.spin);
                ctx.strokeStyle = `rgba(${f.tint}, ${(f.alpha * 0.58).toFixed(3)})`;
                ctx.lineWidth = 0.65;
                const arm = f.r * 1.35;
                ctx.beginPath();
                for (let k = 0; k < 3; k++) {
                    const ang = (k * Math.PI) / 3;
                    const dx = Math.cos(ang) * arm;
                    const dy = Math.sin(ang) * arm;
                    ctx.moveTo(-dx, -dy);
                    ctx.lineTo(dx, dy);
                }
                ctx.stroke();
                ctx.restore();
            }
        }
    }

    function _renderStars(dt, staticFrame) {
        const w = viewW;
        const h = viewH;

        // Delicate midnight zenith tint + whisper aurora veil
        const sky = ctx.createRadialGradient(w * 0.72, h * 0.08, 20, w * 0.65, h * 0.18, Math.max(w, h) * 0.72);
        sky.addColorStop(0, 'rgba(40, 76, 128, 0.095)');
        sky.addColorStop(0.5, 'rgba(30, 58, 95, 0.04)');
        sky.addColorStop(1, 'rgba(10, 14, 23, 0)');
        ctx.fillStyle = sky;
        ctx.fillRect(0, 0, w, h);

        const aurora = ctx.createRadialGradient(w * 0.24, h * 0.22, 10, w * 0.28, h * 0.24, w * 0.42);
        aurora.addColorStop(0, 'rgba(45, 212, 191, 0.032)');
        aurora.addColorStop(1, 'rgba(45, 212, 191, 0)');
        ctx.fillStyle = aurora;
        ctx.fillRect(0, 0, w, h);

        // Twinkling starfield
        for (let i = 0; i < starField.length; i++) {
            const s = starField[i];
            if (dt > 0) s.phase += s.twinkleSpeed * dt;
            const tw = 1 - s.twinkleAmp * 0.5 + Math.sin(s.phase) * (s.twinkleAmp * 0.5);
            const alpha = Math.max(0.05, Math.min(0.65, s.baseAlpha * tw));

            if (s.hero) {
                // Soft halo + 4-point sparkle
                const halo = ctx.createRadialGradient(s.x, s.y, 0, s.x, s.y, s.r * 3.4);
                halo.addColorStop(0, `rgba(${s.color}, ${(alpha * 0.85).toFixed(3)})`);
                halo.addColorStop(0.45, `rgba(${s.color}, ${(alpha * 0.24).toFixed(3)})`);
                halo.addColorStop(1, `rgba(${s.color}, 0)`);
                ctx.fillStyle = halo;
                ctx.beginPath();
                ctx.arc(s.x, s.y, s.r * 3.4, 0, Math.PI * 2);
                ctx.fill();

                ctx.strokeStyle = `rgba(${s.color}, ${(alpha * 0.52).toFixed(3)})`;
                ctx.lineWidth = 0.7;
                const sp = s.r * 3.1;
                ctx.beginPath();
                ctx.moveTo(s.x - sp, s.y);
                ctx.lineTo(s.x + sp, s.y);
                ctx.moveTo(s.x, s.y - sp);
                ctx.lineTo(s.x, s.y + sp);
                ctx.stroke();
            } else {
                ctx.fillStyle = `rgba(${s.color}, ${alpha.toFixed(3)})`;
                ctx.beginPath();
                ctx.arc(s.x, s.y, s.r, 0, Math.PI * 2);
                ctx.fill();
            }
        }

        // Occasional delicate shooting star / comet
        let activeComet = shootingStar;
        if (staticFrame && !activeComet) {
            activeComet = _spawnShootingStar(true);
        } else if (dt > 0) {
            if (!shootingStar) {
                nextCometIn -= dt;
                if (nextCometIn <= 0) {
                    shootingStar = _spawnShootingStar(false);
                    nextCometIn = 8.5 + Math.random() * 6.5;
                }
            }
            if (shootingStar) {
                shootingStar.life += dt;
                shootingStar.x += shootingStar.vx * dt;
                shootingStar.y += shootingStar.vy * dt;
                if (shootingStar.life >= shootingStar.maxLife) {
                    shootingStar = null;
                }
            }
            activeComet = shootingStar;
        }

        if (activeComet) {
            const p = activeComet.life / activeComet.maxLife;
            const env = Math.sin(Math.min(1, p) * Math.PI);
            const headAlpha = 0.56 * env;
            const spd = Math.hypot(activeComet.vx, activeComet.vy) || 1;
            const tx = activeComet.x - (activeComet.vx / spd) * activeComet.tailLen;
            const ty = activeComet.y - (activeComet.vy / spd) * activeComet.tailLen;
            const grad = ctx.createLinearGradient(activeComet.x, activeComet.y, tx, ty);
            grad.addColorStop(0, `rgba(240, 249, 255, ${headAlpha.toFixed(3)})`);
            grad.addColorStop(0.35, `rgba(186, 230, 253, ${(headAlpha * 0.45).toFixed(3)})`);
            grad.addColorStop(1, 'rgba(186, 230, 253, 0)');
            ctx.strokeStyle = grad;
            ctx.lineWidth = 1.5;
            ctx.lineCap = 'round';
            ctx.beginPath();
            ctx.moveTo(activeComet.x, activeComet.y);
            ctx.lineTo(tx, ty);
            ctx.stroke();

            ctx.fillStyle = `rgba(248, 250, 252, ${(headAlpha * 1.1).toFixed(3)})`;
            ctx.beginPath();
            ctx.arc(activeComet.x, activeComet.y, 1.5, 0, Math.PI * 2);
            ctx.fill();
        }

        // Tiny drifting dusk fireflies
        for (let i = 0; i < starFireflies.length; i++) {
            const f = starFireflies[i];
            if (dt > 0) {
                f.phase += f.pulseSpeed * dt;
                f.driftPhase += 0.42 * dt;
                f.x += (f.vx + Math.sin(f.driftPhase) * 4) * dt;
                f.y += (f.vy + Math.cos(f.driftPhase * 0.8) * 3) * dt;
                if (f.x < 16) f.x = w - 16;
                else if (f.x > w - 16) f.x = 16;
                if (f.y < h * 0.50) f.vy = Math.abs(f.vy);
                else if (f.y > h * 0.94) f.vy = -Math.abs(f.vy);
            }
            const glow = 0.25 + 0.75 * (0.5 + 0.5 * Math.sin(f.phase));
            const alpha = 0.28 * glow;
            const rad = ctx.createRadialGradient(f.x, f.y, 0, f.x, f.y, f.r * 4.2);
            rad.addColorStop(0, `rgba(${f.color}, ${(alpha * 1.25).toFixed(3)})`);
            rad.addColorStop(0.45, `rgba(${f.color}, ${(alpha * 0.35).toFixed(3)})`);
            rad.addColorStop(1, `rgba(${f.color}, 0)`);
            ctx.fillStyle = rad;
            ctx.beginPath();
            ctx.arc(f.x, f.y, f.r * 4.2, 0, Math.PI * 2);
            ctx.fill();
        }
    }

    function _drawBirdSilhouette(x, y, span, dir, flapAmt, alpha) {
        ctx.save();
        ctx.translate(x, y);
        if (dir < 0) ctx.scale(-1, 1);
        const wingLift = flapAmt * span * 0.36;
        const half = span * 0.5;
        ctx.strokeStyle = `rgba(186, 224, 232, ${alpha.toFixed(3)})`;
        ctx.lineWidth = Math.max(1.15, span * 0.085);
        ctx.lineCap = 'round';
        ctx.lineJoin = 'round';
        ctx.beginPath();
        // Left wing arc
        ctx.moveTo(-half, -wingLift * 0.75 + span * 0.06);
        ctx.quadraticCurveTo(-half * 0.48, -wingLift - span * 0.16, 0, 0);
        // Right wing arc
        ctx.quadraticCurveTo(half * 0.48, -wingLift - span * 0.16, half, -wingLift * 0.75 + span * 0.06);
        ctx.stroke();

        // Subtle dark core shadow under wings for twilight silhouette contrast
        ctx.strokeStyle = `rgba(8, 20, 26, ${(alpha * 0.7).toFixed(3)})`;
        ctx.lineWidth = Math.max(0.9, span * 0.06);
        ctx.beginPath();
        ctx.moveTo(-half * 0.85, -wingLift * 0.6 + span * 0.1);
        ctx.quadraticCurveTo(0, span * 0.05, half * 0.85, -wingLift * 0.6 + span * 0.1);
        ctx.stroke();
        ctx.restore();
    }

    function _renderForest(dt) {
        const w = viewW;
        const h = viewH;

        // 1. Subtle twilight zenith glow
        const zenith = ctx.createRadialGradient(w * 0.5, 0, 20, w * 0.5, h * 0.12, Math.max(w, h) * 0.75);
        zenith.addColorStop(0, 'rgba(24, 54, 72, 0.085)');
        zenith.addColorStop(0.6, 'rgba(15, 36, 46, 0.03)');
        zenith.addColorStop(1, 'rgba(9, 16, 20, 0)');
        ctx.fillStyle = zenith;
        ctx.fillRect(0, 0, w, h);

        // 2. Calm upper-sky stars
        for (let i = 0; i < forestStars.length; i++) {
            const s = forestStars[i];
            if (dt > 0) s.phase += s.twinkleSpeed * dt;
            const tw = 0.65 + 0.35 * Math.sin(s.phase);
            const alpha = s.baseAlpha * tw;
            ctx.fillStyle = `rgba(${s.color}, ${alpha.toFixed(3)})`;
            ctx.beginPath();
            ctx.arc(s.x, s.y, s.r, 0, Math.PI * 2);
            ctx.fill();
        }

        // 3. Distant gliding birds / owls across upper sky
        for (let i = 0; i < forestBirds.length; i++) {
            const b = forestBirds[i];
            if (dt > 0) {
                b.x += b.speed * dt;
                b.glideCycle += 0.35 * dt;
                // Alternate between gentle wingbeats and calm gliding
                const isGliding = Math.sin(b.glideCycle) > 0.35;
                b.wingPhase += (isGliding ? 0.55 : b.flapSpeed) * dt;
                b.y = b.baseY + Math.sin(b.glideCycle * 0.9 + i) * 14;
                if (b.dir > 0 && b.x > w + 40) b.x = -40;
                else if (b.dir < 0 && b.x < -40) b.x = w + 40;
            }
            const flap = Math.sin(b.wingPhase) * 0.65;
            _drawBirdSilhouette(b.x, b.y, b.span, b.dir, flap, b.alpha);
        }

        // 4. Cached multi-layer conifer forest silhouette along bottom edge
        const cached = _ensureForestCache();
        if (cached) {
            ctx.drawImage(cached, 0, 0, w, h);
        }

        // 5. Whisper-soft forest mist motes drifting upward
        for (let i = 0; i < forestMotes.length; i++) {
            const m = forestMotes[i];
            if (dt > 0) {
                m.phase += 0.5 * dt;
                m.x += (m.vx + Math.sin(m.phase) * 2.5) * dt;
                m.y += m.vy * dt;
                if (m.y < h * 0.38) {
                    m.y = h * 0.94;
                    m.x = ((m.x % w) + w) % w;
                }
                if (m.x > w + 8) m.x = -8;
            }
            ctx.fillStyle = `rgba(186, 230, 228, ${m.alpha.toFixed(3)})`;
            ctx.beginPath();
            ctx.arc(m.x, m.y, m.r, 0, Math.PI * 2);
            ctx.fill();
        }

        // 6. Warm-gold & mint fireflies glowing lazily near the treeline
        for (let i = 0; i < forestFireflies.length; i++) {
            const f = forestFireflies[i];
            if (dt > 0) {
                f.phase += f.pulseSpeed * dt;
                f.swayPhase += 0.55 * dt;
                f.x += (f.vx + Math.sin(f.swayPhase) * 7) * dt;
                f.y += (f.vy + Math.cos(f.swayPhase * 0.75) * 4) * dt;
                if (f.x < 12) f.x = w - 12;
                else if (f.x > w - 12) f.x = 12;
                if (f.y < h * 0.60) f.vy = Math.abs(f.vy) + 1.2;
                else if (f.y > h * 0.96) f.vy = -Math.abs(f.vy) - 1.2;
            }
            const pulse = 0.22 + 0.78 * (0.5 + 0.5 * Math.sin(f.phase));
            const coreA = 0.56 * pulse;
            const haloA = 0.20 * pulse;
            const rad = ctx.createRadialGradient(f.x, f.y, 0, f.x, f.y, f.r * 4.6);
            rad.addColorStop(0, `rgba(${f.color}, ${coreA.toFixed(3)})`);
            rad.addColorStop(0.35, `rgba(${f.color}, ${haloA.toFixed(3)})`);
            rad.addColorStop(1, `rgba(${f.color}, 0)`);
            ctx.fillStyle = rad;
            ctx.beginPath();
            ctx.arc(f.x, f.y, f.r * 4.6, 0, Math.PI * 2);
            ctx.fill();
        }
    }

    function _renderFrame(dt, {staticFrame = false} = {}) {
        if (!canvas || !ctx || currentTheme === 'off') return;
        ctx.clearRect(0, 0, viewW, viewH);
        if (currentTheme === 'snow') _renderSnow(dt);
        else if (currentTheme === 'stars') _renderStars(dt, staticFrame);
        else if (currentTheme === 'forest') _renderForest(dt);
    }

    // === Animation Loop Control ===

    function _stopLoop() {
        if (rafId !== null) {
            cancelAnimationFrame(rafId);
            rafId = null;
        }
        lastFrameTs = 0;
    }

    function _shouldAnimate() {
        return currentTheme !== 'off' && !manualPaused && !document.hidden && !_isReducedMotion();
    }

    function _tick(timestamp) {
        if (!_shouldAnimate()) {
            _stopLoop();
            return;
        }
        if (lastFrameTs && (timestamp - lastFrameTs) < FRAME_INTERVAL_MS) {
            rafId = requestAnimationFrame(_tick);
            return;
        }
        const dt = lastFrameTs ? Math.min(0.1, (timestamp - lastFrameTs) / 1000) : (1 / TARGET_FPS);
        lastFrameTs = timestamp;
        elapsedSec += dt;
        _renderFrame(dt, {staticFrame: false});
        rafId = requestAnimationFrame(_tick);
    }

    function _syncLoop() {
        if (currentTheme === 'off') {
            _stopLoop();
            if (canvas && ctx) {
                ctx.clearRect(0, 0, viewW, viewH);
                canvas.hidden = true;
                canvas.dataset.theme = 'off';
            }
            return;
        }

        _ensureCanvas();
        canvas.hidden = false;
        canvas.dataset.theme = currentTheme;

        if (_isReducedMotion()) {
            // Respect prefers-reduced-motion: stop RAF completely and draw one calm static frame.
            _stopLoop();
            _renderFrame(0, {staticFrame: true});
            return;
        }

        if (document.hidden || manualPaused) {
            _stopLoop();
            return;
        }

        // Draw immediate frame so theme switch feels instant, then start throttled RAF
        _renderFrame(0, {staticFrame: false});
        if (rafId === null) {
            lastFrameTs = 0;
            rafId = requestAnimationFrame(_tick);
        }
    }

    // === Compact Header Picker UI ===

    function _updateUi() {
        const isRu = _isRu();
        const heading = isRu ? 'Фоновая тема' : 'Ambient background';
        const activeLabel = _themeLabel(currentTheme);

        if (toggleBtn) {
            toggleBtn.dataset.ambientTheme = currentTheme;
            toggleBtn.dataset.ambientActive = String(currentTheme !== 'off');
            toggleBtn.setAttribute('aria-pressed', String(currentTheme !== 'off'));
            const tip = `${heading}: ${activeLabel}`;
            toggleBtn.title = tip;
            toggleBtn.setAttribute('aria-label', tip);
            toggleBtn.innerHTML = `${_iconSvg(currentTheme)}<span class="ambient-active-dot" aria-hidden="true"></span>`;
        }

        if (popoverEl) {
            const titleEl = popoverEl.querySelector('.ambient-popover-title');
            if (titleEl) titleEl.textContent = heading;
            popoverEl.querySelectorAll('button[data-ambient-choice]').forEach(btn => {
                const choice = btn.dataset.ambientChoice;
                const selected = choice === currentTheme;
                btn.classList.toggle('is-active', selected);
                btn.setAttribute('aria-checked', String(selected));
                const nameEl = btn.querySelector('.ambient-opt-name');
                const descEl = btn.querySelector('.ambient-opt-desc');
                const checkEl = btn.querySelector('.ambient-opt-check');
                if (nameEl) nameEl.textContent = _themeLabel(choice);
                if (descEl) descEl.textContent = _themeDesc(choice);
                if (checkEl) checkEl.textContent = selected ? '✓' : '';
            });
        }
    }

    function _positionPopover() {
        if (!popoverEl || !toggleBtn || !popoverOpen) return;
        const rect = toggleBtn.getBoundingClientRect();
        const popW = popoverEl.offsetWidth || 228;
        const margin = 8;
        let left = rect.right - popW;
        if (left < margin) left = margin;
        if (left + popW > window.innerWidth - margin) {
            left = Math.max(margin, window.innerWidth - popW - margin);
        }
        const top = Math.min(window.innerHeight - 180, rect.bottom + 6);
        popoverEl.style.left = `${Math.round(left)}px`;
        popoverEl.style.top = `${Math.round(top)}px`;
    }

    function _setPopoverOpen(open) {
        popoverOpen = Boolean(open);
        if (!popoverEl || !toggleBtn) return;
        popoverEl.classList.toggle('hidden', !popoverOpen);
        toggleBtn.setAttribute('aria-expanded', String(popoverOpen));
        if (popoverOpen) {
            _updateUi();
            _positionPopover();
        }
    }

    function _mountPickerUi() {
        const topStrip = document.getElementById('top-strip');
        if (!topStrip) return;

        toggleBtn = document.getElementById('ambient-theme-btn');
        if (!toggleBtn) {
            toggleBtn = document.createElement('button');
            toggleBtn.id = 'ambient-theme-btn';
            toggleBtn.type = 'button';
            toggleBtn.className = 'strip-btn ambient-theme-btn';
            toggleBtn.setAttribute('aria-haspopup', 'menu');
            toggleBtn.setAttribute('aria-expanded', 'false');
            toggleBtn.setAttribute('aria-controls', 'ambient-theme-popover');

            const themeToggle = document.getElementById('theme-toggle');
            if (themeToggle && themeToggle.parentNode === topStrip) {
                topStrip.insertBefore(toggleBtn, themeToggle);
            } else {
                topStrip.appendChild(toggleBtn);
            }
        }

        popoverEl = document.getElementById('ambient-theme-popover');
        if (!popoverEl) {
            popoverEl = document.createElement('div');
            popoverEl.id = 'ambient-theme-popover';
            popoverEl.className = 'ambient-theme-popover hidden';
            popoverEl.setAttribute('role', 'menu');
            popoverEl.setAttribute('aria-label', _isRu() ? 'Фоновая тема' : 'Ambient background');

            const head = document.createElement('div');
            head.className = 'ambient-popover-head';
            const titleSpan = document.createElement('span');
            titleSpan.className = 'ambient-popover-title';
            head.appendChild(titleSpan);
            popoverEl.appendChild(head);

            const list = document.createElement('div');
            list.className = 'ambient-popover-list';
            for (const item of THEMES) {
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'ambient-theme-option';
                btn.setAttribute('role', 'menuitemradio');
                btn.setAttribute('aria-checked', 'false');
                btn.dataset.ambientChoice = item.id;
                const iconHtml = item.id === 'off' ? _offOptionIconSvg() : _iconSvg(item.id);
                btn.innerHTML =
                    `<span class="ambient-opt-icon">${iconHtml}</span>` +
                    `<span class="ambient-opt-text"><span class="ambient-opt-name"></span><span class="ambient-opt-desc"></span></span>` +
                    `<span class="ambient-opt-check" aria-hidden="true"></span>`;
                btn.addEventListener('click', (e) => {
                    e.stopPropagation();
                    setTheme(item.id);
                    _setPopoverOpen(false);
                });
                list.appendChild(btn);
            }
            popoverEl.appendChild(list);
            document.body.appendChild(popoverEl);
        }

        if (toggleBtn.dataset.ambientBound !== '1') {
            toggleBtn.dataset.ambientBound = '1';
            toggleBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                _setPopoverOpen(!popoverOpen);
            });
            document.addEventListener('click', (e) => {
                if (!popoverOpen) return;
                if (popoverEl.contains(e.target) || toggleBtn.contains(e.target)) return;
                _setPopoverOpen(false);
            });
            document.addEventListener('keydown', (e) => {
                if (e.key === 'Escape' && popoverOpen) {
                    _setPopoverOpen(false);
                    toggleBtn.focus();
                }
            });
        }

        _updateUi();
    }

    // === Public API ===

    function setTheme(themeId, {persist = true} = {}) {
        const next = _normalizeTheme(themeId);
        currentTheme = next;
        if (document.documentElement) {
            document.documentElement.dataset.ambientTheme = next;
        }
        if (persist) {
            _saveTheme(next);
        }
        if (next !== 'off') {
            _ensureCanvas();
            _syncCanvasSize();
            _rebuildSceneForTheme(next);
        }
        _updateUi();
        _syncLoop();
        if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
            window.dispatchEvent(new CustomEvent('orchestra:ambient-theme-change', {detail: {theme: next}}));
        }
        return next;
    }

    function getTheme() {
        return currentTheme;
    }

    function listThemes() {
        return THEMES.map(t => ({
            id: t.id,
            label: _isRu() ? t.labelRu : t.labelEn,
            labelRu: t.labelRu,
            labelEn: t.labelEn,
            description: _isRu() ? t.descRu : t.descEn,
        }));
    }

    function pause() {
        manualPaused = true;
        _stopLoop();
    }

    function resume() {
        manualPaused = false;
        _syncLoop();
    }

    function getState() {
        return {
            theme: currentTheme,
            running: rafId !== null,
            paused: manualPaused,
            hidden: Boolean(document.hidden),
            reducedMotion: _isReducedMotion(),
            fpsCap: TARGET_FPS,
        };
    }

    // === Event Listeners & Boot ===

    function _onVisibilityChange() {
        if (document.hidden) {
            _stopLoop();
        } else {
            _syncLoop();
        }
    }

    function _onResize() {
        if (popoverOpen) _positionPopover();
        if (currentTheme === 'off') return;
        if (_syncCanvasSize()) {
            if (_isReducedMotion() || manualPaused || document.hidden) {
                _renderFrame(0, {staticFrame: true});
            }
        }
    }

    function _onReducedMotionChange() {
        _syncLoop();
    }

    function _boot() {
        _mountPickerUi();
        _ensureCanvas();

        document.addEventListener('visibilitychange', _onVisibilityChange);
        window.addEventListener('resize', _onResize, {passive: true});
        if (typeof ResizeObserver === 'function') {
            resizeObserver = new ResizeObserver(_onResize);
            resizeObserver.observe(document.documentElement);
        }
        if (typeof window.matchMedia === 'function') {
            reducedMotionMql = window.matchMedia('(prefers-reduced-motion: reduce)');
            if (typeof reducedMotionMql.addEventListener === 'function') {
                reducedMotionMql.addEventListener('change', _onReducedMotionChange);
            } else if (typeof reducedMotionMql.addListener === 'function') {
                reducedMotionMql.addListener(_onReducedMotionChange);
            }
        }

        const initial = _readSavedTheme();
        setTheme(initial, {persist: false});
    }

    window.OrchestraAmbientThemes = {
        setTheme,
        getTheme,
        listThemes,
        pause,
        resume,
        getState,
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', _boot);
    } else {
        _boot();
    }
})();
