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
    // Aucun appel réseau au retour sur un onglet, au clic ou au clavier.
    const contexte = document.querySelector('meta[name="mkm-contexte"]')?.content;
    if (!contexte) return;
    let avant = JSON.parse(document.querySelector('meta[name="mkm-alertes"]').content);
    const titres = {bas:'Produits au seuil ou en dessous', credit:'Factures à crédit',
        livraisons:'Livraisons en attente', ruptures:'Ruptures en magasin'};
    let canal;
    try {
        canal = new BroadcastChannel('mkm-alertes-' + contexte);
        canal.onmessage = e => afficher(e.data);
    } catch { /* Les compteurs de cette fenêtre restent disponibles. */ }

    function afficher(compteurs) {
        if ('credit' in compteurs) {
            for (const [selecteur, classe] of [
                ['.topbar a[href="/factures_credit"]', 'dot'],
                ['.sidebar-nav a[href="/factures_credit"]', 'badge bg-danger rounded-pill']
            ]) {
                const lien = document.querySelector(selecteur);
                if (!lien) continue;
                const badge = lien.querySelector('.' + classe.split(' ')[0]) || document.createElement('span');
                badge.className = classe;
                badge.textContent = compteurs.credit;
                if (compteurs.credit) lien.append(badge);
                else badge.remove();
            }
        }
        if (!document.hidden) {
            for (const [cle, valeur] of Object.entries(compteurs)) {
                if (valeur > avant[cle]) window.showNotification?.(titres[cle] + ' : ' + valeur, 'warning');
            }
        }
        avant = compteurs;
    }

    // Sur un autre poste, le vendeur peut demander les chiffres sans recharger la caisse.
    document.addEventListener('click', async e => {
        const bouton = e.target.closest('[data-actualiser-alertes]');
        if (!bouton || bouton.disabled) return;
        bouton.disabled = true;
        try {
            const r = await fetch('/api/alertes', {cache:'no-store', signal:AbortSignal.timeout(15000)});
            if (r.status === 401 || r.redirected) return location.assign('/login');
            if (!r.ok) throw new Error();
            const valeurs = await r.json();
            afficher(valeurs);
            canal?.postMessage(valeurs);
            window.showNotification?.(Object.entries(valeurs).map(([k,v]) => titres[k] + ' : ' + v).join(' · '), 'info');
        } catch {
            window.showNotification?.('Alertes indisponibles. Vérifiez votre connexion.', 'warning');
        } finally {
            bouton.disabled = false;
        }
    });

    document.addEventListener('mkm:alertes', e => {
        afficher(e.detail);
        canal?.postMessage(e.detail);
    });
    document.addEventListener('DOMContentLoaded', () => canal?.postMessage(avant));
})();
