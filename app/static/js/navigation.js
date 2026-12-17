// Navigation fluide et protection contre le double envoi des formulaires.
// - barre de progression fine pendant le chargement d'une page ;
// - le menu latéral garde sa position de défilement d'une page à l'autre ;
// - préchargement des pages au survol / au toucher (navigateurs sans « speculation rules ») ;
// - un formulaire envoyé ne peut pas être renvoyé par un double clic.
(function () {
    'use strict';

    // Liens qui ne doivent jamais être préchargés (actions ou téléchargements)
    const EXCLUS = /^\/(logout|telecharger_base_donnees|api\/|static\/)/;

    function lienInterne(a) {
        if (!a || !a.href || a.target === '_blank' || a.hasAttribute('download')) return null;
        if (a.hasAttribute('data-no-loading') || a.getAttribute('href').startsWith('#')) return null;
        const url = new URL(a.href, location.href);
        if (url.origin !== location.origin) return null;
        if (url.pathname === location.pathname && url.search === location.search) return null;
        return url;
    }

    // ----- Fondu entre les pages -----
    // Le navigateur peut annuler le fondu (onglet en arrière-plan, page sans thème…) :
    // c'est sans conséquence, on évite seulement l'erreur dans la console.
    function silencieux(e) {
        const vt = e.viewTransition;
        if (!vt) return;
        ['ready', 'finished', 'updateCallbackDone'].forEach(p => vt[p] && vt[p].catch(() => {}));
    }
    window.addEventListener('pageswap', silencieux);
    window.addEventListener('pagereveal', silencieux);

    // ----- Barre de progression -----
    const barre = document.createElement('div');
    barre.id = 'barre-navigation';
    document.documentElement.appendChild(barre);
    let minuterie = null;

    function demarrerBarre() {
        clearTimeout(minuterie);
        barre.className = 'active';
        barre.style.width = '0';
        requestAnimationFrame(() => { barre.style.width = '75%'; });
        // Si rien ne se passe (téléchargement, erreur réseau), on la retire
        minuterie = setTimeout(arreterBarre, 12000);
    }
    function arreterBarre() {
        clearTimeout(minuterie);
        barre.className = '';
        barre.style.width = '0';
    }
    window.demarrerBarreNavigation = demarrerBarre;
    window.arreterBarreNavigation = arreterBarre;

    document.addEventListener('click', function (e) {
        if (e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
        const a = e.target.closest('a[href]');
        const url = lienInterne(a);
        if (!url || /^\/(telecharger_base_donnees|api\/|static\/)/.test(url.pathname)) return;
        // Laisser le temps aux scripts de la page d'annuler le clic
        setTimeout(() => { if (!e.defaultPrevented) demarrerBarre(); }, 0);
    });

    // Retour arrière / page restaurée depuis le cache : tout remettre à zéro
    window.addEventListener('pageshow', function () {
        arreterBarre();
        document.querySelectorAll('form[data-envoi-en-cours]').forEach(debloquerFormulaire);
    });

    // ----- Position de défilement du menu latéral -----
    const menu = document.querySelector('.sidebar-nav');
    if (menu) {
        const pos = sessionStorage.getItem('menuDefilement');
        if (pos) menu.scrollTop = +pos;
        window.addEventListener('pagehide', () => sessionStorage.setItem('menuDefilement', menu.scrollTop));
    }

    // ----- Préchargement (secours pour Firefox / anciens navigateurs) -----
    const supporteSpeculation = HTMLScriptElement.supports && HTMLScriptElement.supports('speculationrules');
    if (!supporteSpeculation) {
        const dejaCharge = new Set();
        const precharger = function (e) {
            const url = lienInterne(e.target.closest && e.target.closest('a[href]'));
            if (!url || EXCLUS.test(url.pathname) || dejaCharge.has(url.href)) return;
            dejaCharge.add(url.href);
            const l = document.createElement('link');
            l.rel = 'prefetch'; l.href = url.href;
            document.head.appendChild(l);
        };
        document.addEventListener('mouseover', precharger, { passive: true });
        document.addEventListener('touchstart', precharger, { passive: true });
    }

    // ----- Protection contre le double envoi -----
    function bloquerFormulaire(form, bouton) {
        form.setAttribute('data-envoi-en-cours', '');
        form.querySelectorAll('button[type=submit], button:not([type]), input[type=submit]').forEach(b => {
            b.dataset.etaitDesactive = b.disabled ? '1' : '';
            b.disabled = true;
        });
        if (bouton && bouton.tagName === 'BUTTON' && !bouton.dataset.texteOrigine) {
            bouton.dataset.texteOrigine = bouton.innerHTML;
            bouton.innerHTML = '<span class="spinner-border spinner-border-sm me-2" role="status" aria-hidden="true"></span>Envoi…';
        }
        // Sécurité : réactiver si la page ne change pas (export, impression, erreur réseau)
        form._minuterieEnvoi = setTimeout(() => debloquerFormulaire(form), 8000);
    }
    function debloquerFormulaire(form) {
        clearTimeout(form._minuterieEnvoi);
        form.removeAttribute('data-envoi-en-cours');
        form.querySelectorAll('button, input[type=submit]').forEach(b => {
            if (b.dataset.texteOrigine) { b.innerHTML = b.dataset.texteOrigine; delete b.dataset.texteOrigine; }
            if ('etaitDesactive' in b.dataset) { b.disabled = b.dataset.etaitDesactive === '1'; delete b.dataset.etaitDesactive; }
        });
    }
    window.debloquerFormulaire = debloquerFormulaire;

    document.addEventListener('submit', function (e) {
        const form = e.target;
        if (form.hasAttribute('data-envoi-en-cours')) { e.preventDefault(); return; }
        // Formulaire traité par la page elle-même (AJAX, validation) : on n'y touche pas
        if (e.defaultPrevented || form.target === '_blank' || form.hasAttribute('data-sans-blocage')) return;
        const bouton = e.submitter;
        // Marqué tout de suite : un 2e clic, même immédiat, est ignoré.
        form.setAttribute('data-envoi-en-cours', '');
        // Les boutons sont désactivés juste après, pour que le bouton cliqué
        // (son nom et sa valeur) soit bien transmis au serveur.
        setTimeout(function () {
            // Annulé par la page (validation…) : on libère. Envoyé en arrière-plan : on bloque.
            if (e.defaultPrevented && !form._envoiFond) { form.removeAttribute('data-envoi-en-cours'); return; }
            form._envoiFond = false;
            bloquerFormulaire(form, bouton);
            demarrerBarre();
        }, 0);
    });
})();
