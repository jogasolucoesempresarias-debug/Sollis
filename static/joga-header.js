'use strict';
/* Cabeçalho único do JOGA Analytics.

   Antes cada página trazia o próprio cabeçalho escrito à mão. Com 12 arquivos, eles
   divergiram: o Admin usava outra classe e não tinha `.brand` (o que deixou a página sem o
   seletor de área e sem caminho de volta), e 3 páginas simplesmente não tinham link de Admin.
   Aqui existe UMA definição do menu, então essa classe de bug deixa de ser possível.

   Dois modos, porque as áreas são legitimamente diferentes:
     • DONO    (Comercial e Administração) — renderiza a barra inteira.
     • ENXERTO (Compras) — a barra do módulo tem controles funcionais (Unidade, Comprador),
       então não é substituída: recebe só o seletor de área e o bloco de conta.

   O esqueleto é montado de forma SÍNCRONA, antes de qualquer script de página rodar. Os
   scripts das páginas escrevem em #userInfo dentro de try/catch com handler vazio — se o
   elemento não existisse no momento certo, o TypeError seria engolido e a inicialização da
   página morreria em silêncio. Só o que depende do usuário é preenchido depois do /api/me. */
(function () {
  const AREAS = {
    comercial: { rotulo: 'Comercial', href: '/', dica: 'Vendas, carteira e clientes' },
    compras: { rotulo: 'Gestão de Estoque', href: '/estoque/', dica: 'Reposição, ruptura, validade e pedidos' },
  };
  const ROTULO_ADMIN = 'Administração';

  // Menu do Comercial — fonte única. `perfis` limita quem enxerga o item.
  const MENU = [
    { href: '/', rotulo: 'Dashboard' },
    { href: '/carteira', rotulo: 'Carteira' },
    { href: '/metas', rotulo: 'Metas' },
    { href: '/faturamento', rotulo: 'Faturamento', exceto: ['vendedor'] },
    { href: '/cadastros', rotulo: 'Cadastros', exceto: ['vendedor'] },
    { href: '/vendedores', rotulo: 'Vendedores', exceto: ['vendedor'] },
    { href: '/categorias', rotulo: 'Categorias' },
    { href: '/abc', rotulo: 'Curva ABC' },
    { href: '/mix', rotulo: 'Mix' },
    { href: '/radar', rotulo: 'Radar' },
    { href: '/tendencias', rotulo: 'Tendências' },
    { href: '/gerencial', rotulo: 'Gerencial' },
    { href: '/recuperacao', rotulo: 'Recuperação' },
    { href: '/evolucao', rotulo: 'Evolução' },
  ];

  const emCompras = () => location.pathname.startsWith('/estoque');
  const emAdmin = () => location.pathname === '/admin' || location.pathname.startsWith('/admin/');

  function localAtual() {
    if (emCompras()) return 'compras';
    if (emAdmin()) return 'admin';
    return 'comercial';
  }

  const CSS = `
  /* O link de Admin nasce com o atributo [hidden] e só é revelado para admin. Sem esta regra
     ele apareceria para TODO MUNDO: [hidden] do navegador é 'display:none', mas a página
     define '.btn-sm { display:inline-block }' — estilo de autor vence o do agente, com a mesma
     especificidade. Falha silenciosa clássica: nenhum erro, só UI de administração exposta. */
  [data-joga-header] [hidden] { display: none !important; }

  .area-sw { position: relative; margin-left: 14px; }
  .area-sw__btn {
    display: flex; align-items: center; gap: 7px; cursor: pointer;
    padding: 7px 12px; border-radius: 8px; font-size: .82rem; font-weight: 600;
    background: var(--surface2, #1a2235); border: 1px solid var(--border, #1e293b);
    color: var(--text, #e2e8f0); font-family: inherit; line-height: 1;
  }
  .area-sw__btn:hover { border-color: var(--accent, #38bdf8); color: var(--accent, #38bdf8); }
  .area-sw__btn svg { width: 10px; height: 10px; opacity: .7; }
  .area-sw__menu {
    position: absolute; top: calc(100% + 6px); left: 0; z-index: 900; min-width: 216px;
    background: var(--surface, #111827); border: 1px solid var(--border, #1e293b);
    border-radius: 10px; padding: 6px; box-shadow: 0 10px 30px rgba(0,0,0,.45);
  }
  .area-sw__menu[hidden] { display: none; }
  .area-sw__item {
    display: block; padding: 9px 11px; border-radius: 7px; text-decoration: none;
    color: var(--text, #e2e8f0); font-size: .82rem;
  }
  .area-sw__item:hover { background: var(--surface2, #1a2235); }
  .area-sw__item small { display: block; color: var(--text-dim, #94a3b8); font-size: .7rem; margin-top: 2px; }
  .area-sw__item.on { color: var(--accent, #38bdf8); }
  .area-sw__sep { height: 1px; background: var(--border, #1e293b); margin: 5px 4px; }

  /* Bloco de conta injetado no Compras, cuja barra própria não tem Admin nem Sair. */
  .area-conta { display: flex; align-items: center; gap: 8px; margin-left: auto; }
  .area-conta__nome {
    font-size: .72rem; color: var(--text-dim, #94a3b8);
    font-family: 'JetBrains Mono', monospace; white-space: nowrap;
  }
  .area-conta a {
    padding: 6px 11px; border-radius: 7px; font-size: .78rem; text-decoration: none;
    background: var(--surface2, #1a2235); border: 1px solid var(--border, #1e293b);
    color: var(--text, #e2e8f0); white-space: nowrap;
  }
  .area-conta a:hover { border-color: var(--accent, #38bdf8); color: var(--accent, #38bdf8); }

  .tema-btn {
    cursor: pointer; line-height: 1; font-size: .95rem;
    padding: 6px 10px; border-radius: 7px;
    background: var(--surface2, #1a2235); border: 1px solid var(--border, #1e293b);
  }
  .tema-btn:hover { border-color: var(--accent, #38bdf8); }

  /* Filtro de empresa (Sollis × Active): vale para todas as telas do painel. */
  .emp-sel { display: inline-flex; align-items: center; gap: 6px; margin-top: 8px; flex-wrap: wrap; }
  .emp-sel__rot { font-size: .7rem; font-weight: 700; letter-spacing: .06em; text-transform: uppercase;
    color: var(--text-dim, #94a3b8); margin-right: 2px; }
  .emp-sel__grp { display: inline-flex; border: 1px solid var(--border, #1e293b); border-radius: 8px; overflow: hidden; }
  .emp-sel__grp button { cursor: pointer; font-family: inherit; font-size: .8rem; font-weight: 600; line-height: 1;
    padding: 7px 13px; border: 0; background: var(--surface2, #1a2235); color: var(--text, #e2e8f0); }
  .emp-sel__grp button + button { border-left: 1px solid var(--border, #1e293b); }
  .emp-sel__grp button:hover { color: var(--accent, #38bdf8); }
  .emp-sel__grp button.on { background: var(--accent, #38bdf8); color: #06121f; }
  .emp-sel__aviso { font-size: .74rem; color: var(--accent, #38bdf8); font-weight: 600; }
  `;

  function injetarCSS() {
    if (document.getElementById('joga-header-css')) return;
    const st = document.createElement('style');
    st.id = 'joga-header-css';
    st.textContent = CSS;
    document.head.appendChild(st);
  }

  // ── Esqueleto (síncrono) ────────────────────────────────────────────────────────────────
  // Renderiza a barra completa nas páginas "donas". Os itens que dependem do usuário nascem
  // ocultos e são revelados depois do /api/me — nunca o contrário, para um erro de rede não
  // acabar exibindo link de administração para quem não é admin.
  // Item do menu da tela atual: o próprio caminho ou uma subpágina dele (/vendedor/11 → Vendedores).
  const SUBPAGINAS = { '/vendedores': ['/vendedor/'] };
  function ativo(href, aqui) {
    const limpa = s => (s.length > 1 ? s.replace(/\/+$/, '') : s);
    const h = limpa(href), a = limpa(aqui);
    if (h === a) return true;
    return (SUBPAGINAS[h] || []).some(p => a.startsWith(p));
  }

  function montarEsqueleto() {
    const barra = document.querySelector('.top-bar[data-joga-header], .topbar[data-joga-header]');
    if (!barra) return null;

    const titulo = barra.getAttribute('data-titulo') || 'JOGA Analytics';
    const aqui = location.pathname;
    const itens = emAdmin() ? [] : MENU;   // Administração é neutra: não carrega o menu do Comercial

    barra.innerHTML = `
      <div class="brand">
        <div class="mark" style="background:none;overflow:hidden;padding:0"><img src="/static/joga-mark.svg" alt="JOGA" style="width:100%;height:100%;display:block"></div>
        <div>
          <h1>${titulo}</h1>
          <div class="meta" id="userInfo"></div>
        </div>
      </div>
      <div class="nav">
        ${itens.map(i => `<a href="${i.href}" class="btn-sm${ativo(i.href, aqui) ? ' active' : ''}" ${ativo(i.href, aqui) ? 'aria-current="page"' : ''}
             data-menu="${i.href}" ${i.exceto ? `data-exceto="${i.exceto.join(',')}"` : ''}
             >${i.rotulo}</a>`).join('')}
        <a href="/admin/comercial" class="btn-sm${aqui.startsWith('/admin/comercial') ? ' active' : ''}" data-so-admin hidden>Preços e condições</a>
        <a href="/registro" class="btn-sm${aqui.startsWith('/registro') ? ' active' : ''}" data-so-admin hidden>Registro</a>
        <a href="/admin" class="btn-sm${emAdmin() && !aqui.startsWith('/admin/comercial') ? ' active' : ''}" data-so-admin hidden>Admin</a>
        <a href="/logout" class="btn-sm">Sair</a>
      </div>`;
    return barra;
  }

  // ── Seletor de área ─────────────────────────────────────────────────────────────────────
  function inserirNaBarra(el) {
    const barra = document.querySelector('.top-bar, .topbar');
    if (!barra) return false;
    const marca = barra.querySelector('.brand');
    if (marca) marca.insertAdjacentElement('afterend', el);
    else if (barra.firstElementChild) barra.firstElementChild.insertAdjacentElement('afterend', el);
    else barra.appendChild(el);
    return true;
  }

  function montarSeletor(efetivas, ehAdmin) {
    if (document.querySelector('.area-sw')) return;
    const atual = localAtual();

    const wrap = document.createElement('div');
    wrap.className = 'area-sw';

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'area-sw__btn';
    btn.setAttribute('aria-haspopup', 'true');
    btn.setAttribute('aria-expanded', 'false');
    const rotulo = atual === 'admin' ? ROTULO_ADMIN : (AREAS[atual] || {}).rotulo || 'Área';
    btn.innerHTML = `${rotulo}
      <svg viewBox="0 0 10 6" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M1 1l4 4 4-4"/></svg>`;

    const itemAdmin = ehAdmin
      ? `<a class="area-sw__item${atual === 'admin' ? ' on' : ''}" href="/admin">
           ${ROTULO_ADMIN}<small>Usuários, acessos e relatórios</small></a>` : '';

    const menu = document.createElement('div');
    menu.className = 'area-sw__menu';
    menu.hidden = true;
    menu.innerHTML =
      efetivas.map(a => `<a class="area-sw__item${a === atual ? ' on' : ''}" href="${AREAS[a].href}">
           ${AREAS[a].rotulo}<small>${AREAS[a].dica}</small></a>`).join('') +
      `<div class="area-sw__sep"></div>${itemAdmin}` +
      // Portal só faz sentido com 2+ áreas (escolher e fixar a padrão); com uma, o login já vai direto
      (efetivas.length > 1
        ? `<a class="area-sw__item" href="/portal">Portal de entrada<small>Escolher e fixar a área padrão</small></a>` : '');

    const fechar = () => { menu.hidden = true; btn.setAttribute('aria-expanded', 'false'); };
    btn.addEventListener('click', e => {
      e.stopPropagation();
      menu.hidden = !menu.hidden;
      btn.setAttribute('aria-expanded', String(!menu.hidden));
    });
    document.addEventListener('click', fechar);
    document.addEventListener('keydown', e => { if (e.key === 'Escape') fechar(); });
    menu.addEventListener('click', e => e.stopPropagation());

    wrap.appendChild(btn);
    wrap.appendChild(menu);
    inserirNaBarra(wrap);
  }

  // ── Bloco de conta (só no Compras) ──────────────────────────────────────────────────────
  function montarConta(me) {
    if (!emCompras()) return;               // as demais páginas já têm o delas
    const bar = document.querySelector('.topbar');
    if (!bar || document.querySelector('.area-conta')) return;

    const box = document.createElement('div');
    box.className = 'area-conta';
    const admin = me.role === 'admin'
      ? '<a href="/admin" title="Administração de usuários">Admin</a>' : '';
    box.innerHTML =
      `<span class="area-conta__nome">${me.nome || ''}${me.role ? ' · ' + me.role : ''}</span>
       ${admin}<a href="/logout">Sair</a>`;
    bar.appendChild(box);
  }

  // ── Troca de tema ───────────────────────────────────────────────────────────────────────
  // O anti-piscada no <head> já aplicou o tema salvo antes da 1ª pintura. Aqui só montamos o
  // botão e reconciliamos com o banco (a escolha pode ter sido feita em outra máquina).
  function temaAtual() {
    return document.documentElement.dataset.tema === 'claro' ? 'claro' : 'escuro';
  }

  // A marca e o loader têm o hexágono claro (some no branco). No tema claro, trocamos pela
  // versão de hexágono escuro (kit de marca da JOGA). O laranja é o mesmo nos dois.
  function trocarArteDaMarca(claro) {
    document.querySelectorAll('img[src*="joga-mark"]').forEach(img => {
      img.src = claro ? '/static/joga-mark-claro.svg' : '/static/joga-mark.svg';
    });
    document.querySelectorAll('img[src*="joga-loader"]').forEach(img => {
      img.src = claro ? '/static/joga-loader-claro.svg' : '/static/joga-loader.svg';
    });
  }

  function aplicarTema(t) {
    if (t === 'claro') document.documentElement.dataset.tema = 'claro';
    else document.documentElement.removeAttribute('data-tema');   // ausência = escuro (default)
    try { localStorage.setItem('joga:tema', t); } catch (e) { /* modo privado: sem persistência local */ }
    if (window.aplicarTemaChart) window.aplicarTemaChart();       // gráficos futuros já saem no tom certo
    trocarArteDaMarca(t === 'claro');
    const b = document.querySelector('.tema-btn');
    if (b) b.textContent = t === 'claro' ? '🌙' : '☀️';           // mostra o que o clique VAI fazer
  }

  function montarToggleTema() {
    if (document.querySelector('.tema-btn')) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'tema-btn';
    btn.title = 'Alternar tema claro/escuro';
    btn.textContent = temaAtual() === 'claro' ? '🌙' : '☀️';
    btn.addEventListener('click', () => {
      const novo = temaAtual() === 'claro' ? 'escuro' : 'claro';
      aplicarTema(novo);
      // Persiste no banco para seguir a pessoa; falha de rede não desfaz a troca local.
      fetch('/api/me/tema', {
        method: 'PUT', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ tema: novo }),
      }).catch(() => {});
    });
    // Encaixa junto dos controles de conta: antes do "Sair" no menu, ou no bloco de conta do Compras.
    const sairNav = document.querySelector('.nav a[href="/logout"]');
    const conta = document.querySelector('.area-conta');
    if (sairNav) sairNav.insertAdjacentElement('beforebegin', btn);
    else if (conta) conta.insertBefore(btn, conta.firstChild);
    else (document.querySelector('.top-bar, .topbar') || document.body).appendChild(btn);
  }

  // ── Ajustes dependentes do usuário ──────────────────────────────────────────────────────
  function aplicarPerfil(me) {
    const el = document.getElementById('userInfo');
    if (el && !el.textContent.trim()) {
      el.textContent = `${me.nome || ''} · ${me.role || ''}` +
        (me.codusur ? ' · RCA ' + me.codusur : '');
    }

    // Admin: revelado só para admin (nasce hidden — falha de rede não expõe).
    if (me.role === 'admin') document.querySelectorAll('[data-so-admin]').forEach(l => { l.hidden = false; });

    // Itens vetados para certos perfis (ex.: vendedor não vê "Vendedores").
    document.querySelectorAll('[data-exceto]').forEach(a => {
      if (a.getAttribute('data-exceto').split(',').includes(me.role)) a.style.display = 'none';
    });

    // Comercial indisponível (módulo não contratado ou usuário sem a área): os links somem.
    const temModulo = !(me.modulos || []).length || (me.modulos || []).includes('comercial');
    const temArea = (me.areas || []).includes('comercial');
    if (!temModulo || !temArea) {
      document.querySelectorAll('[data-menu]').forEach(a => { a.style.display = 'none'; });
    }
  }

  // ── Filtro de empresa (Sollis × Active) ──────────────────────────────────────────────────
  // A escolha fica no cookie `empresa` (o servidor lê em toda consulta, inclusive exportações) e
  // vale para todas as telas do painel. O app do vendedor não usa o filtro.
  function montarEmpresa(me) {
    const emps = me.empresas || [];
    if (emps.length < 2 || document.querySelector('.emp-sel')) return;
    if (location.pathname.startsWith('/admin') || location.pathname.startsWith('/faturamento')
        || location.pathname.startsWith('/cadastros')) return;   // telas de operação: sempre as duas
    const atual = me.empresa || null;
    const box = document.createElement('div');
    box.className = 'emp-sel';
    const opcoes = [{ codigo: null, nome: 'Ambas' }, ...emps];
    box.innerHTML = '<span class="emp-sel__rot">Empresa</span><span class="emp-sel__grp">' +
      opcoes.map(o => `<button type="button" data-emp="${o.codigo ?? ''}" class="${(o.codigo ?? null) === atual ? 'on' : ''}">${
        String(o.nome).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]))}</button>`).join('') +
      '</span>' + (atual ? `<span class="emp-sel__aviso">mostrando só ${
        (emps.find(e => e.codigo === atual) || {}).nome || ''}</span>` : '');
    box.addEventListener('click', ev => {
      const b = ev.target.closest('button[data-emp]');
      if (!b) return;
      const v = b.dataset.emp;
      document.cookie = v ? `empresa=${v}; path=/; max-age=31536000; samesite=lax` : 'empresa=; path=/; max-age=0; samesite=lax';
      location.reload();
    });
    if (atual) {   // textos de "empresa toda" das telas passam a dizer qual empresa está na tela
      const nome = (emps.find(e => e.codigo === atual) || {}).nome || '';
      const ajustar = () => document.querySelectorAll('.chips-empty').forEach(el => {
        if (el.textContent.includes('(empresa toda)')) el.textContent = el.textContent.replace('(empresa toda)', `(só ${nome})`);
      });
      ajustar();
      new MutationObserver(() => requestAnimationFrame(ajustar)).observe(document.body, { childList: true, subtree: true });
    }
    const ancora = document.getElementById('biRefresh') || document.getElementById('userInfo');
    if (ancora && ancora.parentNode) {
      const wrap = document.createElement('div');
      wrap.appendChild(box);
      ancora.parentNode.insertBefore(wrap, ancora.nextSibling);
    } else {
      (document.querySelector('.top-bar, .topbar, header') || document.body).appendChild(box);
    }
  }

  function iniciar() {
    // Esqueleto AGORA, de forma síncrona. A tag <script> deste arquivo fica logo depois do
    // placeholder, então quando isto roda o elemento já existe — e qualquer script inline
    // mais abaixo na página encontra #userInfo pronto. Esperar DOMContentLoaded não serviria:
    // script inline no fim do <body> executa ANTES de scripts deferidos.
    injetarCSS();
    montarEsqueleto();
    // O anti-piscada já definiu data-tema; aplica a arte da marca no tom certo desde o load
    // (senão a página que abre no claro mostraria a marca creme por um instante).
    trocarArteDaMarca(temaAtual() === 'claro');

    fetch('/api/me', { credentials: 'same-origin' })
      .then(r => (r.ok ? r.json() : null))
      .then(me => {
        if (!me || !me.ok) return;
        if (me.sem_custo) ocultarCusto();
        if (me.sem_fornecedor) ocultarFornecedor();
        if (me.um_supervisor) ocultarSupervisor();
        montarEmpresa(me);
        aplicarPerfil(me);
        montarConta(me);
        montarToggleTema();
        // Reconcilia com o banco: se a pessoa trocou o tema em outra máquina, o banco vence.
        // (Pode haver 1 flip visível aqui — só quando os dois discordam; depois fica alinhado.)
        if (me.tema && me.tema !== temaAtual()) aplicarTema(me.tema);
        const efetivas = (me.areas || []).filter(a => AREAS[a]);
        // Com 1 área não há troca a fazer — exceto no Admin, onde o seletor é a única saída.
        if (efetivas.length < 2 && !emAdmin()) return;
        montarSeletor(efetivas, me.role === 'admin');
      })
      .catch(() => { /* cabeçalho é acessório: falha não pode derrubar a página */ });
  }

  // ── Base sem custo (SEM_CUSTO=1 no servidor) ─────────────────────────────────────────────
  // A base de vendas não traz custo: lucro = venda e margem = 100% seriam números falsos. Em vez de
  // mexer tela a tela, some aqui toda coluna cujo cabeçalho começa por Lucro/Margem e todo cartão
  // cujo rótulo começa assim. Vale também para o que a página desenha depois (MutationObserver).
  const RE_CUSTO = /^(seu\s+)?(lucro|margem|mg\b|custo|valor\s+m[eé]dio\s*\/\s*kg)/i;  // R$/kg: base sem peso
  function ocultarColunas(raiz, re = RE_CUSTO) {
    raiz.querySelectorAll('th').forEach(th => {
      if (th.dataset.semCusto || !re.test(th.textContent.trim())) return;
      th.dataset.semCusto = '1';
      const tabela = th.closest('table');
      const idx = th.cellIndex;
      if (!tabela || idx < 0) { th.style.display = 'none'; return; }
      const linhaTh = th.parentElement;
      if (linhaTh.cells.length !== tabela.rows[tabela.rows.length - 1].cells.length && tabela.rows.length > 1) {
        th.style.display = 'none';   // cabeçalho com colspan: só o título some
        return;
      }
      tabela.dataset.semCustoCols = ((tabela.dataset.semCustoCols || '') + ',' + idx);
    });
    raiz.querySelectorAll('table[data-sem-custo-cols]').forEach(t => {
      const cols = new Set(t.dataset.semCustoCols.split(',').filter(Boolean).map(Number));
      for (const row of t.rows) cols.forEach(i => { if (row.cells[i]) row.cells[i].style.display = 'none'; });
    });
  }
  function ocultarCartoes(raiz) {
    raiz.querySelectorAll('.label, .l, .kpi-label, .card-label').forEach(el => {
      if (el.dataset.semCusto || !RE_CUSTO.test(el.textContent.trim())) return;
      el.dataset.semCusto = '1';
      const cartao = el.closest('.kpi, .kpi-card, .card, .metric, .stat, .tile') || el.parentElement;
      if (cartao && cartao !== document.body) cartao.style.display = 'none';
    });
  }
  // Gráficos: tira a série "Lucro"/"Margem" (dataset) e a categoria do eixo (ex.: YoY com
  // Receita/Lucro/Positivação) de QUALQUER gráfico Chart.js da página.
  const RE_SERIE_CUSTO = /^(seu\s+)?(lucro|margem)/i;
  const pluginSemCusto = {
    id: 'jogaSemCusto',
    beforeUpdate(chart) {
      if (!document.documentElement.classList.contains('sem-custo')) return;
      const d = chart.data || {};
      (d.datasets || []).forEach(ds => { if (RE_SERIE_CUSTO.test(String(ds.label || '').trim())) ds.hidden = true; });
      const labels = d.labels || [];
      for (let i = labels.length - 1; i >= 0; i--) {
        if (!RE_SERIE_CUSTO.test(String(labels[i] || '').trim())) continue;
        labels.splice(i, 1);
        (d.datasets || []).forEach(ds => { if (Array.isArray(ds.data)) ds.data.splice(i, 1);
          ['backgroundColor', 'borderColor'].forEach(k => { if (Array.isArray(ds[k])) ds[k].splice(i, 1); }); });
      }
    },
  };
  // a legenda também não mostra a série escondida
  function registrarPluginGraficos() {
    if (!window.Chart || window.Chart.__jogaSemCusto) return;
    window.Chart.register(pluginSemCusto);
    window.Chart.__jogaSemCusto = true;
    const filtroAntigo = window.Chart.defaults.plugins.legend.labels.filter;
    window.Chart.defaults.plugins.legend.labels.filter = (item, data) =>
      !(document.documentElement.classList.contains('sem-custo') && RE_SERIE_CUSTO.test(String(item.text || '').trim()))
      && (filtroAntigo ? filtroAntigo(item, data) : true);
  }
  registrarPluginGraficos();
  document.addEventListener('DOMContentLoaded', registrarPluginGraficos);

  function ocultarCusto() {
    document.documentElement.classList.add('sem-custo');
    registrarPluginGraficos();
    if (window.Chart && window.Chart.instances) Object.values(window.Chart.instances).forEach(ch => { try { ch.update(); } catch (e) {} });
    const varrer = () => { ocultarColunas(document); ocultarCartoes(document); };
    varrer();
    let pend = false;
    new MutationObserver(() => {
      if (pend) return;
      pend = true;
      requestAnimationFrame(() => { pend = false; varrer(); });
    }).observe(document.body, { childList: true, subtree: true });
  }

  // Fornecedor: em fabricante (Sollis) o "fornecedor" do produto vendido é a própria divisão — o
  // filtro só repetia o Departamento. SEM_FORNECEDOR=1 esconde o filtro (.so-fornecedor) e a coluna.
  // Um supervisor só: some o filtro de time (rótulo "Supervisor"/"Time (supervisor)") e a coluna de time.
  function ocultarSupervisor() {
    document.documentElement.classList.add('um-supervisor');
    const reCol = /^(time \(supervisor\)|supervisor|time)$/i, reRot = /supervisor/i;
    // Coluna de time: recalculada a cada varredura PELO CABEÇALHO ATUAL. A versão anterior marcava a
    // tabela uma vez: no Gerencial a mesma coluna nasce "Time" e vira "RCA" no drill, e o nome dos
    // vendedores ficava escondido para sempre (03/12/2026).
    const colunasTime = () => document.querySelectorAll('table').forEach(t => {
      const head = t.tHead && t.tHead.rows[t.tHead.rows.length - 1];
      if (!head) return;
      const idx = new Set();
      [...head.cells].forEach((th, i) => { if (reCol.test(th.textContent.trim())) idx.add(i); });
      const antes = t.dataset.umSupCols || '';
      const agora = [...idx].join(',');
      if (antes === agora && !agora) return;
      for (const row of t.rows) [...row.cells].forEach((cel, i) => {
        if (idx.has(i)) cel.style.display = 'none';
        else if (cel.dataset.umSupEscondida) cel.style.display = '';
        if (idx.has(i)) cel.dataset.umSupEscondida = '1'; else delete cel.dataset.umSupEscondida;
      });
      t.dataset.umSupCols = agora;
    });
    const varrer = () => {
      colunasTime();
      document.querySelectorAll('label').forEach(l => {
        if (l.dataset.umSup || !reRot.test(l.textContent)) return;
        // cadastro de usuário (admin) e formulários: o campo de time continua (é ele que dá o acesso do supervisor)
        if (location.pathname.startsWith('/admin') || l.closest('form, dialog, .modal, .modal-bg, .drawer')) return;
        l.dataset.umSup = '1';
        const bloco = l.parentElement;
        // só some o bloco se ele for "rótulo + campo" (não esconder um formulário inteiro por engano)
        if (bloco && bloco.querySelectorAll('select, input').length === 1 && bloco.querySelectorAll('label').length === 1) bloco.style.display = 'none';
      });
    };
    varrer();
    new MutationObserver(() => requestAnimationFrame(varrer)).observe(document.body, { childList: true, subtree: true });
  }

  function ocultarFornecedor() {
    document.documentElement.classList.add('sem-fornecedor');
    const re = /^fornecedor$/i, varrer = () => ocultarColunas(document, re);
    varrer();
    new MutationObserver(() => requestAnimationFrame(varrer)).observe(document.body, { childList: true, subtree: true });
  }

  iniciar();
})();
