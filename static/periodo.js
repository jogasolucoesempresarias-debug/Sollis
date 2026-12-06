/* Seletor de período — o MESMO em todas as telas (Dashboard, Vendedores, Cockpit…).
 *
 *   Periodo.montar(elemento, {chave: 'dashboard', padrao: 'mes_atual', opcoes: [...], aoMudar: fn})
 *   Periodo.valor(chave)  → token aceito pela API (?periodo=): mes_atual, 12m, ytd, range:AAAA-MM-DD:AAAA-MM-DD…
 *   Periodo.rotulo(chave) → texto curto para títulos ("mês atual", "últimos 12 meses", "01/03/26 a 31/05/26")
 *
 * A escolha fica no navegador por tela (localStorage; sem ele, vale o padrão).
 */
(function () {
  const OPCOES = {
    mes_atual: 'Mês atual', mes_anterior: 'Mês anterior', '3m': 'Últimos 3 meses', '6m': 'Últimos 6 meses',
    ytd: 'Ano atual', '12m': 'Últimos 12 meses', ano_anterior: 'Ano anterior', '24m': 'Últimos 24 meses',
    custom: 'Personalizado…',
  };
  const ROT_CURTO = {
    mes_atual: 'mês atual', mes_anterior: 'mês anterior', '3m': 'últimos 3 meses', '6m': 'últimos 6 meses',
    ytd: 'ano atual', '12m': 'últimos 12 meses', ano_anterior: 'ano anterior', '24m': 'últimos 24 meses',
  };
  const estado = {};
  const ler = (k, d) => { try { return localStorage.getItem('joga:periodo:' + k) || d; } catch (e) { return d; } };
  const gravar = (k, v) => { try { localStorage.setItem('joga:periodo:' + k, v); } catch (e) { /* sem storage: só a sessão */ } };
  const br = iso => iso ? iso.slice(8, 10) + '/' + iso.slice(5, 7) + '/' + iso.slice(2, 4) : '';

  function montar(el, cfg) {
    if (!el) return;
    const chave = cfg.chave, padrao = cfg.padrao || '12m';
    const opcoes = cfg.opcoes || Object.keys(OPCOES);
    let v = ler(chave, padrao);
    if (!v.startsWith('range:') && !opcoes.includes(v)) v = padrao;
    estado[chave] = v;
    const ini = v.startsWith('range:') ? v.split(':')[1] : '', fim = v.startsWith('range:') ? v.split(':')[2] : '';
    el.classList.add('periodo-sel');
    el.innerHTML = `<label>${cfg.titulo || 'Período'}</label>
      <select>${opcoes.map(o => `<option value="${o}" ${(v.startsWith('range:') ? 'custom' : v) === o ? 'selected' : ''}>${OPCOES[o] || o}</option>`).join('')}</select>
      <span class="periodo-datas" ${v.startsWith('range:') ? '' : 'hidden'}><input type="date" value="${ini}"> a <input type="date" value="${fim}"></span>`;
    const sel = el.querySelector('select'), datas = el.querySelector('.periodo-datas');
    const [di, df] = datas.querySelectorAll('input');
    const aplicar = nv => {
      if (nv === estado[chave]) return;
      estado[chave] = nv; gravar(chave, nv);
      if (cfg.aoMudar) cfg.aoMudar(nv);
    };
    sel.onchange = () => {
      if (sel.value === 'custom') {
        datas.hidden = false;
        if (di.value && df.value) aplicar(`range:${di.value}:${df.value}`); else di.focus();
      } else { datas.hidden = true; aplicar(sel.value); }
    };
    const datasOk = () => { if (di.value && df.value && di.value <= df.value) aplicar(`range:${di.value}:${df.value}`); };
    di.onchange = datasOk; df.onchange = datasOk;
  }

  window.Periodo = {
    montar,
    valor: chave => estado[chave] || ler(chave, '12m'),
    rotulo: chave => {
      const v = estado[chave] || '';
      if (v.startsWith('range:')) { const [, a, b] = v.split(':'); return `${br(a)} a ${br(b)}`; }
      return ROT_CURTO[v] || v;
    },
  };

  // estilo mínimo, nos tokens do tema (vale em qualquer tela)
  const st = document.createElement('style');
  st.textContent = `.periodo-sel{display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap}
  .periodo-sel label{font-size:.68rem;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--text-dim)}
  .periodo-sel select,.periodo-sel input{background:var(--surface2);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:7px 9px;font:inherit;font-size:.84rem}
  .periodo-sel .periodo-datas{display:inline-flex;align-items:center;gap:6px;color:var(--text-dim);font-size:.8rem}
  .periodo-sel .periodo-datas[hidden]{display:none}`;
  document.head.appendChild(st);
})();
