(() => {
    const form = document.querySelector('#operation-stock');
    const champs = form.elements;
    const lignes = Array.from(document.querySelectorAll('#liste-stock tr[data-produit]'));
    function regler() {
        const comptage = champs.operation.value.startsWith('compter');
        champs.quantite.min = comptage ? 0 : 1;
        champs.quantite.value = '';
        champs.motif.required = comptage;
        document.querySelector('#nature-stock').textContent = comptage
            ? 'Nombre total compté sur place' : 'Quantité à transférer';
    }
    champs.operation.addEventListener('change', regler);
    for (const ligne of lignes) {
        ligne.querySelector('button').addEventListener('click', () => {
            lignes.forEach(l => l.classList.toggle('table-active', l === ligne));
            form.reset();
            const {produit, mag, dep, libre, seuil} = ligne.dataset;
            champs.produit_id.value = produit;
            champs.magasin.value = mag;
            champs.depot.value = dep;
            form.querySelector('fieldset').disabled = false;
            document.querySelector('#article-stock').textContent = ligne.querySelector('button').textContent;
            document.querySelector('#detail-stock').textContent = 'Magasin ' + mag + ' · Dépôt ' + dep + ' · Libre au dépôt ' + libre;
            document.querySelector('#voir-mouvements').href = '/inventaire?produit=' + produit + '#historique';
            const conseil = document.querySelector('#suggestion-stock');
            const manque = Number(seuil) + 1 - Number(mag);
            const transfert = Math.max(0, Math.min(manque, Number(libre)));
            conseil.hidden = manque <= 0;
            conseil.textContent = 'Pour dépasser le seuil de ' + seuil + ' en magasin, transférer ' +
                transfert + ' unité(s) du dépôt. Reste à approvisionner : ' + Math.max(0, manque - transfert) + '.';
            regler();
            champs.operation.focus();
        });
    }
    const filtre = document.querySelector('#filtre-stock');
    const appro = document.querySelector('#filtre-appro');
    function filtrer() {
        const terme = filtre.value.trim().toLowerCase();
        lignes.forEach(l => {
            const bas = Number(l.dataset.mag) <= Number(l.dataset.seuil);
            l.hidden = (appro.checked && !bas) || !l.cells[0].textContent.toLowerCase().includes(terme);
        });
    }
    filtre.addEventListener('input', filtrer);
    appro.addEventListener('change', filtrer);
})();
