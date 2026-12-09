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

  // Menu lateral — fonte única, em grupos. `exceto` esconde o item (e o grupo) de certos perfis;
  // `soAdmin` nasce oculto e só aparece depois do /api/me confirmar admin. `comercial: false` =
  // item administrativo, que não some quando a pessoa não tem a área Comercial.
  const GRUPOS = [
    { nome: 'Vendas', itens: [
      { href: '/', rotulo: 'Dashboard', ic: '📊' },
      { href: '/pedidos', rotulo: 'Pedidos', ic: '🛒' },
      { href: '/metas', rotulo: 'Metas', ic: '🎯' },
      { href: '/carteira', rotulo: 'Carteira', ic: '👥' },
      { href: '/vendedores', rotulo: 'Vendedores', ic: '👔', exceto: ['vendedor'] },
    ] },
    { nome: 'Análises', itens: [
      { href: '/categorias', rotulo: 'Categorias', ic: '🗂️' },
      { href: '/abc', rotulo: 'Curva ABC', ic: '🔠' },
      { href: '/mix', rotulo: 'Mix', ic: '🧩' },
      { href: '/radar', rotulo: 'Radar', ic: '📡' },
      { href: '/tendencias', rotulo: 'Tendências', ic: '📈' },
      { href: '/gerencial', rotulo: 'Gerencial', ic: '🧭' },
      { href: '/recuperacao', rotulo: 'Recuperação', ic: '♻️' },
      { href: '/tratativas', rotulo: 'Tratativas', ic: '📝' },
      { href: '/evolucao', rotulo: 'Evolução', ic: '📅' },
    ] },
    { nome: 'Operação', itens: [
      { href: '/faturamento', rotulo: 'Faturamento', ic: '🧾', exceto: ['vendedor'] },
      { href: '/cadastros', rotulo: 'Cadastros', ic: '📇', exceto: ['vendedor'] },
    ] },
    { nome: 'Administração', soAdmin: true, itens: [
      { href: '/admin/equipe', rotulo: 'Equipe e metas', ic: '🤝', comercial: false },
      { href: '/admin/comercial', rotulo: 'Preços e condições', ic: '💲', comercial: false },
      { href: '/registro', rotulo: 'Registro', ic: '📜', comercial: false },
      { href: '/admin', rotulo: 'Usuários e acessos', ic: '⚙️', comercial: false },
    ] },
  ];
  const CHAVE_RECOLHIDA = 'joga:nav:recolhida';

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
  [data-joga-header] [hidden], .side-nav [hidden] { display: none !important; }

  /* ── Menu lateral (mesmo desenho da Tabela Auditoria) ── */
  :root { --nav-w: 228px; }
  html.nav-recolhida { --nav-w: 60px; }
  html.com-nav { background: var(--bg, #0a0e17); }
  body.tem-sidebar { margin-left: var(--nav-w); transition: margin-left .18s ease; }
  .side-nav { position: fixed; top: 0; left: 0; bottom: 0; width: var(--nav-w); box-sizing: border-box;
    background: var(--surface, #111827); border-right: 1px solid var(--border, #1e293b);
    padding: 14px 12px 12px; display: flex; flex-direction: column; gap: 2px;
    overflow-y: auto; overflow-x: hidden; z-index: 900; transition: width .18s ease;
    font-family: 'DM Sans', -apple-system, 'Segoe UI', Roboto, sans-serif; }
  .side-nav::-webkit-scrollbar { width: 6px; }
  .side-nav::-webkit-scrollbar-thumb { background: var(--border, #1e293b); border-radius: 3px; }
  .side-nav .topo { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 2px 2px 12px; }
  .side-nav .marca { display: flex; align-items: center; gap: 10px; text-decoration: none; color: var(--text, #e2e8f0); min-width: 0; }
  .side-nav .marca img { width: 34px; height: 34px; display: block; flex-shrink: 0; }
  .side-nav .marca .texto { display: flex; flex-direction: column; line-height: 1.1; white-space: nowrap; }
  .side-nav .marca .texto b { font-size: 15px; font-weight: 700; letter-spacing: .3px; }
  .side-nav .marca .texto small { font-size: 9.5px; color: var(--text-dim, #94a3b8); letter-spacing: 2px; text-transform: uppercase; }
  .side-nav .recolher { flex-shrink: 0; width: 26px; height: 26px; border-radius: 7px; cursor: pointer;
    background: transparent; border: 1px solid var(--border, #1e293b); color: var(--text-dim, #94a3b8);
    font-size: 13px; line-height: 1; display: grid; place-items: center; padding: 0; }
  .side-nav .recolher:hover { border-color: var(--accent, #38bdf8); color: var(--accent, #38bdf8); }
  .side-nav .grupo { font-size: 9.5px; text-transform: uppercase; letter-spacing: 1px; color: var(--text-mute, #64748b);
    padding: 12px 9px 4px; white-space: nowrap; font-weight: 600; }
  .side-nav .grupo-sep { display: none; height: 1px; background: var(--border, #1e293b); margin: 8px 6px; }
  .side-nav a.item { display: flex; align-items: center; gap: 10px; padding: 7px 9px; border-radius: 8px;
    color: var(--text-dim, #94a3b8); font-size: 13.5px; font-weight: 500; text-decoration: none;
    white-space: nowrap; transition: background .15s, color .15s; }
  .side-nav a.item .ic { width: 20px; text-align: center; font-size: 14px; flex-shrink: 0; }
  .side-nav a.item:hover { background: var(--surface2, #1a2235); color: var(--text, #e2e8f0); }
  .side-nav a.item.ativo { background: rgba(var(--accent-rgb, 56,189,248), .12); color: var(--accent, #38bdf8);
    box-shadow: inset 2px 0 0 var(--accent, #38bdf8); }
  .side-nav .espaco { flex: 1; min-height: 12px; }
  .side-nav .rodape { border-top: 1px solid var(--border, #1e293b); padding-top: 10px; display: flex; flex-direction: column; gap: 6px; }
  .side-nav .rodape .papel { font-size: 9.5px; text-transform: uppercase; letter-spacing: .6px; color: var(--accent, #38bdf8);
    font-weight: 600; white-space: nowrap; }
  .side-nav .rodape .quem { font-size: 12.5px; color: var(--text-dim, #94a3b8); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .side-nav .rodape .linha { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .side-nav .rodape a.sair { font-size: 12px; color: var(--text-mute, #64748b); text-decoration: none; padding: 4px 0; white-space: nowrap; }
  .side-nav .rodape a.sair:hover { color: var(--red, #f87171); }
  .side-nav .tema-btn { padding: 3px 9px; font-size: .85rem; background: transparent; }
  /* Recolhida: some o texto, não a navegação — o title de cada item vira a dica. */
  html.nav-recolhida .side-nav { padding: 14px 8px 12px; }
  html.nav-recolhida .side-nav .topo { flex-direction: column; gap: 10px; }
  html.nav-recolhida .side-nav .marca .texto, html.nav-recolhida .side-nav .grupo,
  html.nav-recolhida .side-nav a.item .rotulo, html.nav-recolhida .side-nav .rodape .quem,
  html.nav-recolhida .side-nav .rodape .papel { display: none; }
  html.nav-recolhida .side-nav a.item { justify-content: center; padding: 8px 4px; }
  html.nav-recolhida .side-nav .grupo-sep:not([hidden]) { display: block; }
  html.nav-recolhida .side-nav .rodape { align-items: center; }
  html.nav-recolhida .side-nav .rodape .linha { flex-direction: column; }
  /* Tela estreita: sempre a faixa de ícones, e o botão de recolher sai (não há o que abrir). */
  @media (max-width: 900px) {
    :root, html.nav-recolhida { --nav-w: 56px; }
    .side-nav { padding: 12px 6px; }
    .side-nav .topo { flex-direction: column; }
    .side-nav .recolher, .side-nav .marca .texto, .side-nav .grupo, .side-nav a.item .rotulo,
    .side-nav .rodape .quem, .side-nav .rodape .papel { display: none; }
    .side-nav .grupo-sep:not([hidden]) { display: block; }
    .side-nav a.item { justify-content: center; padding: 8px 4px; }
    .side-nav .rodape { align-items: center; }
    .side-nav .rodape .linha { flex-direction: column; }
  }
  @media print { .side-nav { display: none !important; } body.tem-sidebar { margin-left: 0 !important; } }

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
  // O item ativo é o de caminho mais específico: em /admin/comercial acende "Preços e condições",
  // não "Usuários e acessos" (/admin).
  const SUBPAGINAS = { '/vendedores': ['/vendedor/'] };
  function hrefAtivo(aqui) {
    const limpa = s => (s.length > 1 ? s.replace(/\/+$/, '') : s);
    const a = limpa(aqui);
    let melhor = null;
    GRUPOS.forEach(g => g.itens.forEach(({ href }) => {
      const h = limpa(href);
      const casa = h === a || (h !== '/' && a.startsWith(h + '/')) || (SUBPAGINAS[h] || []).some(p => a.startsWith(p));
      if (casa && (!melhor || h.length > melhor.length)) melhor = h;
    }));
    return melhor;
  }

  const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  function lerRecolhida() {
    try { return localStorage.getItem(CHAVE_RECOLHIDA) === '1'; } catch (e) { return false; }
  }

  function alternarMenu() {
    const rec = !document.documentElement.classList.contains('nav-recolhida');
    document.documentElement.classList.toggle('nav-recolhida', rec);
    try { localStorage.setItem(CHAVE_RECOLHIDA, rec ? '1' : '0'); } catch (e) { /* modo privado */ }
    const b = document.querySelector('.side-nav .recolher');
    if (b) { b.textContent = rec ? '»' : '«'; b.title = rec ? 'Mostrar menu' : 'Recolher menu'; }
    // Gráficos e tabelas largas recalculam a largura no resize da janela.
    window.dispatchEvent(new Event('resize'));
    setTimeout(() => window.dispatchEvent(new Event('resize')), 220);
  }

  // Menu lateral: nasce junto com o esqueleto (síncrono), para a página não pular de lugar.
  function montarMenuLateral() {
    if (document.querySelector('.side-nav')) return;
    const rec = lerRecolhida();
    document.documentElement.classList.add('com-nav');
    document.documentElement.classList.toggle('nav-recolhida', rec);
    const atual = hrefAtivo(location.pathname);

    const item = i => {
      const on = i.href === atual;
      const attrs = [
        `href="${i.href}"`, `class="item${on ? ' ativo' : ''}"`, `title="${esc(i.rotulo)}"`,
        on ? 'aria-current="page"' : '',
        i.comercial === false ? '' : `data-menu="${i.href}"`,
        i.exceto ? `data-exceto="${i.exceto.join(',')}"` : '',
      ].filter(Boolean).join(' ');
      return `<a ${attrs}><span class="ic">${i.ic}</span><span class="rotulo">${esc(i.rotulo)}</span></a>`;
    };
    const grupo = g => {
      const adm = g.soAdmin ? ' data-so-admin hidden' : '';
      return `<div class="grupo"${adm}>${esc(g.nome)}</div><div class="grupo-sep"${adm}></div>` +
        g.itens.map(i => (g.soAdmin ? item(i).replace('<a ', '<a data-so-admin hidden ') : item(i))).join('');
    };

    const nav = document.createElement('aside');
    nav.className = 'side-nav';
    nav.setAttribute('aria-label', 'Menu');
    nav.innerHTML = `
      <div class="topo">
        <a class="marca" href="/" title="Início">
          <img src="/static/joga-mark.svg" alt="JOGA">
          <span class="texto"><b>JOGA</b><small>Analytics</small></span>
        </a>
        <button type="button" class="recolher" title="${rec ? 'Mostrar menu' : 'Recolher menu'}">${rec ? '»' : '«'}</button>
      </div>
      ${GRUPOS.map(grupo).join('')}
      <div class="espaco"></div>
      <div class="rodape">
        <span class="papel"></span>
        <span class="quem"></span>
        <div class="linha"><span class="tema-slot"></span><a class="sair" href="/logout" title="Sair">Sair ⎋</a></div>
      </div>`;
    nav.querySelector('.recolher').addEventListener('click', alternarMenu);
    document.body.insertBefore(nav, document.body.firstChild);
    document.body.classList.add('tem-sidebar');
  }

  // Grupo cujo conteúdo todo ficou oculto (perfil sem acesso) não deixa título órfão.
  function limparGrupos() {
    document.querySelectorAll('.side-nav .grupo').forEach(t => {
      const itens = [];
      for (let el = t.nextElementSibling; el && !el.classList.contains('grupo'); el = el.nextElementSibling) {
        if (el.matches('a.item')) itens.push(el);
      }
      const vazio = !itens.some(a => !a.hidden && a.style.display !== 'none');
      t.style.display = vazio ? 'none' : '';
      const sep = t.nextElementSibling;
      if (sep && sep.classList.contains('grupo-sep')) sep.style.display = vazio ? 'none' : '';
    });
  }

  function montarEsqueleto() {
    const barra = document.querySelector('.top-bar[data-joga-header], .topbar[data-joga-header]');
    if (!barra) return null;

    const titulo = barra.getAttribute('data-titulo') || 'JOGA Analytics';
    // A marca e a navegação moram no menu lateral; a barra do topo fica com o título da tela,
    // a linha de informação (#userInfo, que as páginas preenchem) e o filtro de empresa.
    barra.innerHTML = `
      <div class="brand">
        <div>
          <h1>${esc(titulo)}</h1>
          <div class="meta" id="userInfo"></div>
        </div>
      </div>`;
    montarMenuLateral();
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
    // Encaixa junto dos controles de conta: no rodapé do menu lateral, ou no bloco de conta do Compras.
    const slot = document.querySelector('.side-nav .tema-slot');
    const conta = document.querySelector('.area-conta');
    if (slot) slot.appendChild(btn);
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

    // Rodapé do menu lateral: quem está logado.
    const PAPEL = { admin: 'Administrador', supervisor: 'Supervisor', vendedor: 'Vendedor', gerente: 'Gerente' };
    const papel = document.querySelector('.side-nav .papel');
    const quem = document.querySelector('.side-nav .quem');
    if (papel) papel.textContent = '● ' + (PAPEL[me.role] || me.role || '');
    if (quem) { quem.textContent = me.nome || me.email || ''; quem.title = quem.textContent; }
    limparGrupos();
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
        // Com 1 área não há troca a fazer (o menu lateral já leva do Admin de volta ao painel).
        if (efetivas.length < 2) return;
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

  // ── Filtros com lista (input + datalist) no tablet/celular ──────────────────────────────────
  // (06/12/2026, "filtro não está funcionando" na Carteira, no tablet) O navegador só dispara o
  // "change" ao SAIR do campo: escolher "Fulano (6)" na lista não fazia nada até tocar em outro lugar.
  // E com o campo preenchido a lista só mostra o que bate com o texto — para trocar de vendedor era
  // preciso apagar à mão. Aqui, para TODA tela: escolher uma opção da lista aplica na hora; tocar no
  // campo mostra a lista inteira (o valor atual fica no placeholder e volta se nada for escolhido);
  // apagar e sair limpa o filtro.
  (function listasNoToque() {
    const ehLista = el => el instanceof HTMLInputElement && el.list && !el.readOnly && !el.disabled;
    const casa = el => [...el.list.options].some(o => o.value === el.value);
    let ultimo = null;   // {el, valor, t}: o "change" que nós disparamos — o nativo logo depois é repetido
    document.addEventListener('focusin', e => {
      const el = e.target;
      if (!ehLista(el) || !el.value) return;
      el.dataset.jogaAntes = el.value;
      el.dataset.jogaPh = el.placeholder || '';
      el.placeholder = el.value;
      el.value = '';
    });
    document.addEventListener('focusout', e => {
      const el = e.target;
      if (!ehLista(el) || el.dataset.jogaAntes === undefined) return;
      const antes = el.dataset.jogaAntes;
      if (el.value === '' && !el.dataset.jogaMexeu) el.value = antes;            // só passou pelo campo
      el.placeholder = el.dataset.jogaPh || '';
      delete el.dataset.jogaAntes; delete el.dataset.jogaPh; delete el.dataset.jogaMexeu;
      if (el.value === '' && antes) el.dispatchEvent(new Event('change', {bubbles: true}));   // apagou: limpa o filtro
    });
    document.addEventListener('input', e => {
      const el = e.target;
      if (!ehLista(el)) return;
      el.dataset.jogaMexeu = '1';
      if (!el.value || !casa(el)) return;
      delete el.dataset.jogaAntes; delete el.dataset.jogaMexeu;
      el.placeholder = el.dataset.jogaPh !== undefined ? el.dataset.jogaPh : el.placeholder;
      delete el.dataset.jogaPh;
      ultimo = {el, valor: el.value, t: Date.now()};
      el.dispatchEvent(new Event('change', {bubbles: true}));
      if (matchMedia('(pointer: coarse)').matches) el.blur();                   // fecha o teclado no tablet
    });
    document.addEventListener('change', e => {      // o "change" nativo que vem logo depois do nosso: ignora
      const u = ultimo;
      if (!e.isTrusted || !u || u.el !== e.target || u.valor !== e.target.value || Date.now() - u.t > 1500) return;
      ultimo = null;
      e.stopImmediatePropagation();
    }, true);
  })();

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
