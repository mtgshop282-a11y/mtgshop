// Envoi des formulaires sans recharger la page.
//
// Deux niveaux, choisis automatiquement pour chaque page :
//  - niveau 1 : le formulaire part en arrière-plan, seul le contenu de la page est
//    remplacé par la réponse du serveur, puis les scripts de la page sont relancés
//    (dans un espace isolé, après avoir retiré ce qu'ils avaient posé sur la fenêtre
//    et le document). Pas de clignotement, la position est gardée.
//  - niveau 2 (page avec un script externe, ou navigateur trop ancien) : envoi
//    classique, mais on revient au même endroit de la page.
//
// Ce fichier est chargé dans <head>, avant tous les scripts des pages.
// Un formulaire peut refuser l'envoi en arrière-plan avec l'attribut data-sans-ajax.
(function () {
    'use strict';

    const PAGES_EXCLUES = /^\/(login|inscription|logout)\b/;
    const ajoutOrigine = EventTarget.prototype.addEventListener;
    const intervalleOrigine = window.setInterval;
    const delaiOrigine = window.setTimeout;

    let suivi = { ecouteurs: [], intervalles: [], delais: [] };   // ce que les scripts de la page ont posé
    let enInit = 0;            // > 0 pendant un DOMContentLoaded / load de la page
    let enRelance = false;     // pendant la ré-exécution des scripts de la page
    let attente = null;        // DOMContentLoaded / load à lancer après la relance
    let pageCompatible = true;
    let chargementTermine = false;
    let compteurFormulaires = 0;

    const contenu = () => document.querySelector('.main-content');

    // Diagnostic : window.raisonsEnvoiClassique dans la console
    const raisons = window.raisonsEnvoiClassique = [];
    function refuser(raison) { pageCompatible = false; if (raisons.length < 20) raisons.push(raison); }

    function estScriptDePage(s) {
        return !!(s && !s.src && s.id !== 'script-layout' && !s.hasAttribute('data-gabarit') && (!s.type || /^(text|application)\/javascript$/i.test(s.type)));
    }
    const parLaPage = () => enRelance || enInit > 0 || estScriptDePage(document.currentScript);

    // ----- Suivi des écouteurs et minuteries posés par la page -----
    EventTarget.prototype.addEventListener = function (type, fn, opts) {
        if (typeof fn === 'function' && parLaPage()) {
            const initialisation = (this === document && type === 'DOMContentLoaded') || (this === window && type === 'load');
            if (initialisation && attente) {          // relance : lancé juste après les scripts
                attente.push(fn);
                return;
            }
            if (initialisation) {
                const original = fn;
                fn = function (e) {
                    enInit++;
                    try { return original.call(this, e); } finally { enInit--; }
                };
            }
            suivi.ecouteurs.push([this, type, fn, opts]);
        }
        return ajoutOrigine.call(this, type, fn, opts);
    };
    window.setInterval = function () {
        const id = intervalleOrigine.apply(window, arguments);
        if (parLaPage()) suivi.intervalles.push(id);
        return id;
    };
    window.setTimeout = function () {
        const id = delaiOrigine.apply(window, arguments);
        if (parLaPage()) suivi.delais.push(id);
        return id;
    };

    function nettoyerPage() {
        suivi.ecouteurs.forEach(([cible, type, fn, opts]) => {
            try { cible.removeEventListener(type, fn, opts); } catch (err) { /* ignoré */ }
        });
        suivi.intervalles.forEach(id => clearInterval(id));
        suivi.delais.forEach(id => clearTimeout(id));
        suivi = { ecouteurs: [], intervalles: [], delais: [] };
    }

    // Scripts propres à la page : ceux du contenu et ceux placés après le script du gabarit
    function scriptsDePage(doc) {
        const tous = Array.from(doc.querySelectorAll('script'));
        const iGabarit = tous.findIndex(s => s.id === 'script-layout');
        return tous.filter((s, i) => (s.closest('.main-content') || (iGabarit >= 0 && i > iGabarit)));
    }

    // Prépare (compile) les scripts de la page reçue ; une erreur de syntaxe est levée ici,
    // avant toute modification de la page.
    function preparerScripts(doc) {
        const code = scriptsDePage(doc).filter(estScriptDePage).map(s => s.textContent).join('\n;\n');
        // Les fonctions appelées par les boutons (onclick="...") doivent rester globales
        const noms = new Set();
        const re = /(?:^|[^\w$.])function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(/g;
        let m;
        while ((m = re.exec(code))) noms.add(m[1]);
        const exports = Array.from(noms).map(n =>
            `try{if(typeof ${n}==='function')window.${n}=${n}}catch(e){}`).join('\n');
        return new Function(code + '\n;\n' + exports);
    }

    function relancerScripts(executer) {
        attente = [];
        enRelance = true;
        try { executer(); }
        catch (err) { console.error(err); }
        finally { enRelance = false; }
        const inits = attente;
        attente = null;
        enInit++;
        try {
            inits.forEach(fn => {
                try { fn.call(document, new Event('DOMContentLoaded')); } catch (err) { console.error(err); }
            });
        } finally { enInit--; }
    }

    window.addEventListener('load', function () {
        chargementTermine = true;
        if (!contenu()) refuser('pas de contenu');
        scriptsDePage(document).forEach(s => {
            if (s.src) refuser('script externe : ' + s.src.split('/').pop());
        });
        restaurerDefilement();
    });

    // ----- Niveau 2 : retour au même endroit après un envoi classique -----
    const CLE = 'retourFormulaire';
    function memoriserDefilement() {
        sessionStorage.setItem(CLE, JSON.stringify({ page: location.pathname, y: window.scrollY, t: Date.now() }));
    }
    function restaurerDefilement() {
        const brut = sessionStorage.getItem(CLE);
        if (!brut) return;
        sessionStorage.removeItem(CLE);
        try {
            const d = JSON.parse(brut);
            if (d.page === location.pathname && Date.now() - d.t < 20000) window.scrollTo({ top: d.y, behavior: 'instant' });
        } catch (err) { /* ignoré */ }
    }
    document.addEventListener('DOMContentLoaded', function () {
        // Le plus tôt possible, pour éviter un saut visible ; refait au « load ».
        const brut = sessionStorage.getItem(CLE);
        if (!brut) return;
        try {
            const d = JSON.parse(brut);
            if (d.page === location.pathname && Date.now() - d.t < 20000) window.scrollTo({ top: d.y, behavior: 'instant' });
        } catch (err) { /* ignoré */ }
    });

    // ----- Niveau 1 : envoi en arrière-plan -----
    function fermerFenetres() {
        document.querySelectorAll('.modal').forEach(m => {
            const inst = window.bootstrap && bootstrap.Modal.getInstance(m);
            if (inst) { try { inst.dispose(); } catch (err) { /* ignoré */ } }
        });
        document.querySelectorAll('.modal-backdrop, .tooltip, .popover').forEach(el => el.remove());
        document.body.classList.remove('modal-open');
        document.body.style.removeProperty('overflow');
        document.body.style.removeProperty('padding-right');
    }

    function visible(el) {
        const r = el.getBoundingClientRect();
        return r.bottom > 0 && r.top < window.innerHeight;
    }

    function annoncerMessages(zone) {
        if (typeof window.showNotification !== 'function') return;
        zone.querySelectorAll('.alert').forEach(a => {
            if (visible(a)) return;
            const type = a.classList.contains('alert-success') ? 'success'
                : a.classList.contains('alert-danger') ? 'error'
                : a.classList.contains('alert-warning') ? 'warning' : 'info';
            const texte = a.textContent.replace(/\s+/g, ' ').replace(/×$/, '').trim();
            if (texte) window.showNotification(texte, type);
        });
    }

    function remplacerContenu(doc, sansAnnonce) {
        const nouveau = doc.querySelector('.main-content');
        const actuel = contenu();
        if (!nouveau || !actuel) return false;
        if (scriptsDePage(doc).some(s => s.src)) return false;
        // Sécurité : si un formulaire de la page reçue a perdu ses champs (HTML mal
        // imbriqué), on ne remplace pas le contenu : un rechargement normal sera fait.
        const formsActuels = Array.from(actuel.querySelectorAll('form'));
        const formsNeufs = Array.from(nouveau.querySelectorAll('form'));
        if (formsNeufs.some((f, i) => f.elements.length === 0
            && formsActuels[i] && formsActuels[i].elements.length > 0)) return false;
        const executer = preparerScripts(doc);
        nouveau.querySelectorAll('script').forEach(s => s.remove());
        // HTML « réparé » par le navigateur (formulaire placé dans un tableau…) : les
        // champs ne sont pas à l'intérieur de leur formulaire et perdraient ce lien en
        // étant déplacés. On le rend explicite avec l'attribut form="…".
        nouveau.querySelectorAll('input, select, textarea, button, fieldset, output, object').forEach(el => {
            const f = el.form;
            if (f && !f.contains(el) && !el.hasAttribute('form')) {
                if (!f.id) f.id = 'formulaire-auto-' + (++compteurFormulaires);
                el.setAttribute('form', f.id);
            }
        });

        fermerFenetres();
        nettoyerPage();
        actuel.replaceChildren(...Array.from(nouveau.childNodes).map(n => document.adoptNode(n)));

        // Compteurs de la barre du haut (factures en crédit, messages)
        const actionsNeuves = doc.querySelector('.topbar-actions');
        const actions = document.querySelector('.topbar-actions');
        if (actionsNeuves && actions) actions.innerHTML = actionsNeuves.innerHTML;
        if (doc.title) document.title = doc.title;

        relancerScripts(executer);
        actuel.querySelectorAll('[data-bs-toggle="tooltip"]').forEach(el => {
            if (!bootstrap.Tooltip.getInstance(el)) {
                try { new bootstrap.Tooltip(el); } catch (err) { /* ignoré */ }
            }
        });
        if (!sansAnnonce) annoncerMessages(actuel);
        return true;
    }

    function nomFichier(reponse) {
        const cd = reponse.headers.get('Content-Disposition') || '';
        const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
        return m ? decodeURIComponent(m[1]) : 'fichier';
    }

    async function envoyerEnArrierePlan(form, bouton) {
        let donnees;
        try { donnees = new FormData(form, bouton || undefined); }
        catch (err) { donnees = new FormData(form); }
        if (bouton && bouton.name && !donnees.has(bouton.name)) donnees.append(bouton.name, bouton.value);

        const fin = () => {
            if (window.debloquerFormulaire) window.debloquerFormulaire(form);
            if (window.arreterBarreNavigation) window.arreterBarreNavigation();
        };
        let reponse;
        try {
            reponse = await fetch(form.action || location.href, {
                method: 'POST', body: donnees, credentials: 'same-origin',
                headers: { 'X-Envoi-Fond': '1' }
            });
        } catch (err) {
            fin();
            if (window.showNotification) showNotification("Connexion impossible : l'opération n'a pas été envoyée. Réessayez.", 'error');
            return;
        }

        const url = new URL(reponse.url || location.href);
        const type = reponse.headers.get('Content-Type') || '';

        if (!type.includes('text/html')) {
            // Fichier renvoyé (export…) : on le télécharge
            const blob = await reponse.blob();
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = nomFichier(reponse);
            document.body.appendChild(a); a.click(); a.remove();
            setTimeout(() => URL.revokeObjectURL(a.href), 10000);
            fin();
            return;
        }

        const html = await reponse.text();
        const memePage = url.origin === location.origin
            && url.pathname === location.pathname && url.search === location.search;
        if (!memePage || !reponse.ok) {
            // Autre page (ou erreur serveur) : on y va normalement, sans renvoyer le formulaire
            if (reponse.ok) { location.assign(url.href); return; }
            fin();
            if (window.showNotification) showNotification("Le serveur a rencontré une erreur (" + reponse.status + "). L'opération n'a peut-être pas été enregistrée : vérifiez avant de recommencer.", 'error', 9000);
            return;
        }

        const doc = new DOMParser().parseFromString(html, 'text/html');
        let ok = false;
        try { ok = remplacerContenu(doc); } catch (err) { console.error(err); }
        if (!ok) { location.assign(url.href); return; }
        fin();
    }

    // Écouteur sur la fenêtre : il passe après ceux de la page (validations qui annulent l'envoi).
    window.addEventListener('submit', function (e) {
        const form = e.target;
        if (e.defaultPrevented || !(form instanceof HTMLFormElement)) return;
        if ((form.getAttribute('method') || 'get').toLowerCase() !== 'post') return;
        if (form.target === '_blank' || form.hasAttribute('data-sans-ajax')) return;

        const action = new URL(form.action || location.href, location.href);
        const possible = pageCompatible && chargementTermine && window.fetch && window.DOMParser
            && action.origin === location.origin
            && !PAGES_EXCLUES.test(location.pathname) && !PAGES_EXCLUES.test(action.pathname);

        if (!possible) { memoriserDefilement(); return; }   // envoi classique
        e.preventDefault();
        form._envoiFond = true;
        envoyerEnArrierePlan(form, e.submitter);
    });

    window.envoiSansRechargementActif = () => pageCompatible && chargementTermine;

    // Remplace location.reload() dans les pages : recharge seulement le contenu.
    // Avec { silencieux: true } (actualisation automatique), ne fait rien si
    // l'utilisateur est en train de saisir ou si une fenêtre est ouverte.
    let rafraichissementEnCours = false;
    window.rafraichirContenu = async function (options) {
        const silencieux = options && options.silencieux;
        if (silencieux) {
            const actif = document.activeElement;
            if (document.hidden || document.querySelector('.modal.show')
                || (actif && /^(INPUT|TEXTAREA|SELECT)$/.test(actif.tagName))) return;
        }
        if (!(pageCompatible && chargementTermine && window.fetch && window.DOMParser)) {
            memoriserDefilement(); location.reload(); return;
        }
        if (rafraichissementEnCours) return;
        rafraichissementEnCours = true;
        try {
            const reponse = await fetch(location.href, { credentials: 'same-origin' });
            const url = new URL(reponse.url);
            const type = reponse.headers.get('Content-Type') || '';
            if (!reponse.ok || !type.includes('text/html') || url.pathname !== location.pathname) {
                if (!silencieux) { memoriserDefilement(); location.reload(); }
                return;
            }
            const doc = new DOMParser().parseFromString(await reponse.text(), 'text/html');
            if (!remplacerContenu(doc, silencieux) && !silencieux) { memoriserDefilement(); location.reload(); }
        } catch (err) {
            if (!silencieux) { memoriserDefilement(); location.reload(); }
        } finally {
            rafraichissementEnCours = false;
        }
    };
})();
