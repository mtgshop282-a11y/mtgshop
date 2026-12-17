(() => {
    const root = document.documentElement;
    let theme = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    try {
        theme = localStorage.getItem('theme') || theme;
        root.classList.toggle('menu-ferme', localStorage.getItem('menu-ferme') === 'true');
    } catch {}
    root.dataset.bsTheme = theme;
    document.addEventListener('click', e => {
        if (!e.target.closest('.theme-toggle')) return;
        theme = theme === 'dark' ? 'light' : 'dark';
        root.dataset.bsTheme = theme;
        try { localStorage.setItem('theme', theme); } catch {}
    });
    document.addEventListener('keydown', e => {
        if (e.key !== 'F2' || document.querySelector('.modal.show')) return;
        const modal = document.querySelector('#produitModal');
        if (!modal) return;
        e.preventDefault();
        bootstrap.Modal.getOrCreateInstance(modal).show();
    });
    document.addEventListener('shown.bs.modal', e => {
        if (e.target.id === 'produitModal') document.querySelector('#searchProduitModal')?.focus();
    });
    document.addEventListener('DOMContentLoaded', () => {
        if (!document.querySelector('.topbar')) return;
        let avant, enCours = false;
        const titres = {bas:'Produits au seuil ou en dessous', credit:'Factures à crédit', livraisons:'Livraisons en attente', ruptures:'Ruptures en magasin'};
        async function actualiser() {
            if (document.hidden || enCours) return;
            enCours = true;
            try {
                const rep = await fetch('/api/alertes', {cache:'no-store'});
                if (rep.status === 401 || rep.redirected) {
                    location.assign('/login');
                    return;
                }
                if (!rep.ok) return;
                const compteurs = await rep.json();
                const lien = document.querySelector('.topbar a[href="/factures_credit"]');
                if (lien && 'credit' in compteurs) {
                    const badge = lien.querySelector('.dot') || document.createElement('span');
                    badge.className = 'dot';
                    badge.textContent = compteurs.credit;
                    if (compteurs.credit) lien.append(badge);
                    else badge.remove();
                }
                for (const [cle, valeur] of Object.entries(compteurs)) {
                    if (avant && valeur > avant[cle]) window.showNotification(titres[cle] + ' : ' + valeur, 'warning');
                }
                avant = compteurs;
            } catch { /* Nouvelle tentative au prochain cycle. */ }
            finally { enCours = false; }
        }
        // L'en-tête est déjà rempli au chargement. Aucun appel sur un poste inactif.
        const delai = 5 * 60 * 1000;
        let prochaine = Date.now() + delai;
        function siNecessaire() {
            if (document.hidden || enCours || Date.now() < prochaine) return;
            prochaine = Date.now() + delai;
            actualiser();
        }
        for (const evenement of ['pointerdown', 'keydown', 'visibilitychange']) {
            document.addEventListener(evenement, siNecessaire, {passive:true});
        }
    });
})();
