// Une recherche repart en première page, l’impression et le CSV utilisent tous les résultats.
(() => {
    const parId = id => document.getElementById(id);
    const params = new URLSearchParams(location.search);
    const champs = ['filterDateStart','filterDateEnd','filterClient','filterFacture','filterVendeur',
        'filterPaiement','filterLivraison','filterMontantMin','filterMontantMax','searchGlobal',
        'searchTransaction','filterType','filterSort','recherche','dateDebut','dateFin','filtreType']
        .map(parId).filter(Boolean);
    function url(sortie) {
        const p = new URLSearchParams();
        if (params.get('taille')==='50') p.set('taille','50');
        for (const e of champs) if (e.value.trim()) p.set(e.id,e.value.trim());
        if (sortie) p.set('sortie',sortie);
        return location.pathname+'?'+p;
    }
    function chercher() { location.assign(url()); }
    function clic(id, action) {
        parId(id)?.addEventListener('click',e=>{e.preventDefault();action();});
    }
    for (const e of champs) {
        if(params.has(e.id)) e.value=params.get(e.id);
        else if (e.id==='filterClient') e.value=params.get('search')||'';
        e.addEventListener('keydown',ev=>{if(ev.key==='Enter'){ev.preventDefault();chercher();}});
        if(e.tagName==='SELECT') e.addEventListener('change',chercher);
    }
    clic('appliquerListe',chercher);
    clic('lancerRecherche',chercher);
    for(const id of ['resetFilters','clearFilters']) clic(id,()=>location.assign(location.pathname+(params.get('taille')==='50'?'?taille=50':'')));
    for(const id of ['exportCSV','exportButton']) clic(id,()=>location.assign(url('csv')));
    clic('printButton',()=>window.open(url('imprimer'),'_blank','noopener'));
    function iso(d){ return [d.getFullYear(),String(d.getMonth()+1).padStart(2,'0'),String(d.getDate()).padStart(2,'0')].join('-'); }
    for (const id of ['btnToday','btnWeek','btnMonth']) clic(id,()=>{
        let a=new Date(), b=new Date();
        if(id==='btnWeek'){a.setDate(a.getDate()-(a.getDay()+6)%7);b=new Date(a);b.setDate(a.getDate()+6);}
        if(id==='btnMonth'){a.setDate(1);b=new Date(a.getFullYear(),a.getMonth()+1,0);}
        parId('filterDateStart').value=iso(a);
        parId('filterDateEnd').value=iso(b);
        chercher();
    });
})();
