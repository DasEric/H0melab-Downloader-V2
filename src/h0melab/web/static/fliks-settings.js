/* Fliks request polling: own save button, like the other integrations. */
(() => {
  const el = id => document.getElementById(id);
  if (!el('fliksSettings')) return;
  const status = message => { el('fliksStatus').textContent = message; };
  const when = seconds => seconds ? new Date(seconds * 1000).toLocaleString() : 'noch nie';

  async function load() {
    const cfg = await apiFetch('/api/integrations/fliks/status', {timeoutMs: 15000});
    el('fliksEnabled').checked = cfg.enabled;
    el('fliksPlugin').checked = cfg.plugin;
    el('fliksUrl').value = cfg.url;
    el('fliksInterval').value = cfg.interval;
    el('fliksKey').value = '';
    el('fliksClearKey').checked = false;
    const parts = [
      cfg.enabled ? (cfg.plugin ? 'Aktiv (Plugin)' : 'Aktiv') : 'Deaktiviert',
      `API-Key ${cfg.key_set ? 'gespeichert' : 'fehlt'}`,
      `TMDB ${cfg.tmdb_configured ? 'konfiguriert' : 'fehlt'}`,
      `Ziele ${cfg.targets_configured ? 'konfiguriert' : 'fehlen'}`,
      `Letzte Abfrage: ${when(cfg.last_poll)}`,
    ];
    if (cfg.last_error) parts.push(`Fehler: ${cfg.last_error}`);
    status(parts.join(' · '));
  }

  el('saveFliks').addEventListener('click', async () => {
    const button = el('saveFliks'); button.disabled = true;
    try {
      const body = {
        enabled: el('fliksEnabled').checked,
        plugin: el('fliksPlugin').checked,
        url: el('fliksUrl').value.trim(),
        interval: Number(el('fliksInterval').value),
      };
      if (el('fliksClearKey').checked) body.api_key = '';
      else if (el('fliksKey').value.trim()) body.api_key = el('fliksKey').value.trim();
      await apiSend('/api/settings', 'PUT', {fliks: body});
      await load();
    } catch (error) { status(error.message); }
    finally { button.disabled = false; }
  });

  el('testFliks').addEventListener('click', async () => {
    try {
      const result = await apiSend('/api/integrations/fliks/test', 'POST', {});
      const rights = el('fliksPlugin').checked ? 'Titel lesen und neu einlesen' : 'Anfragen lesen und Titel neu einlesen';
      status(`Verbindung erfolgreich${result.version ? ` (Fliks ${result.version})` : ''}. Der API-Key darf ${rights}.`);
    } catch (error) { status(error.message); }
  });

  el('syncFliks').addEventListener('click', async () => {
    const button = el('syncFliks'); button.disabled = true;
    try {
      const result = await apiSend('/api/integrations/fliks/sync', 'POST', {});
      status(result.added ? `${result.added} neue Anfrage(n) übernommen.` : 'Keine neuen genehmigten Anfragen.');
    } catch (error) { status(error.message); }
    finally { button.disabled = false; }
  });

  load().catch(error => status(error.message));

  /* Renaming older files to TMDB's episode numbers: preview first, then confirm. */
  const renumberUrl = '/api/integrations/fliks/renumber';
  const say = message => { el('fliksRenumberStatus').textContent = message; };
  const result = el('fliksRenumberResult');
  const why = {title: 'Folgentitel', through: 'durchgehende Zählung'};
  let series = [];

  async function loadSeries() {
    const select = el('fliksRenumberSeries');
    try {
      series = (await apiFetch(renumberUrl, {timeoutMs: 30000})).series || [];
      select.innerHTML = series.length
        ? series.map(row => `<option value="${row.id}">${esc(row.title)}</option>`).join('')
        : '<option value="">Keine Serien in Fliks</option>';
    } catch (error) {
      select.innerHTML = '<option value="">Fliks nicht erreichbar</option>';
      say(error.message);
    }
  }

  const fileList = (label, files) => files.length
    ? `<details><summary>${esc(label)} (${files.length})</summary><div class="renumber-list"><ul>${
        files.map(name => `<li>${esc(name)}</li>`).join('')}</ul></div></details>`
    : '';

  function showPlan(plan) {
    const rows = plan.changes.map(row => `<tr><td>${esc(row.from)}</td><td>→</td><td>${esc(row.to)}</td>
      <td>${esc(row.episode)}</td><td>${esc(why[row.reason] || '')}</td></tr>`).join('');
    result.innerHTML = `
      <p class="hint"><strong>${esc(plan.title)}</strong>: ${plan.files} Dateien, ${plan.unchanged} passen schon,
        ${plan.changes.length} bekommen eine neue Nummer.</p>
      ${rows ? `<div class="renumber-list"><table>${rows}</table></div>` : ''}
      ${fileList('Nicht zuzuordnen, bleiben wie sie sind', plan.unmatched)}
      ${fileList('Neuer Name schon vergeben, bleiben wie sie sind', plan.conflicts)}
      ${fileList('Bitte ansehen: gleiche Nummer wie eine Datei, die umbenannt wird, aber ohne Titel', plan.check)}
      ${rows ? `<div class="action-row"><button type="button" class="btn btn-primary" id="fliksRenumberApply">
        ${plan.changes.length} Datei(en) umbenennen</button></div>` : ''}`;
    const apply = el('fliksRenumberApply');
    if (!apply) return;
    apply.addEventListener('click', async () => {
      if (!confirm(`${plan.changes.length} Datei(en) von ${plan.title} umbenennen? Fliks liest die Serie danach neu ein.`)) return;
      apply.disabled = true;
      say('Benenne um …');
      try {
        const done = await apiSend(`${renumberUrl}/${plan.media_id}`, 'POST', {token: plan.token});
        say(`${done.renamed} Datei(en) umbenannt${done.failed.length ? `, ${done.failed.length} nicht (siehe Log)` : ''}. Fliks liest ${plan.title} gleich neu ein.`);
        await preview(plan.media_id, true);
      } catch (error) { say(error.message); apply.disabled = false; }
    });
  }

  async function preview(mediaId, quiet) {
    if (!quiet) say('Vergleiche die Dateien mit TMDB …');
    result.innerHTML = '';
    const plan = await apiFetch(`${renumberUrl}/${mediaId}`, {timeoutMs: 180000});
    if (!quiet) say('');
    showPlan(plan);
  }

  el('fliksRenumberPreview').addEventListener('click', async () => {
    const mediaId = el('fliksRenumberSeries').value;
    if (!mediaId) return;
    const button = el('fliksRenumberPreview'); button.disabled = true;
    try { await preview(mediaId); } catch (error) { say(error.message); }
    finally { button.disabled = false; }
  });

  el('fliksRenumberAll').addEventListener('click', async () => {
    const button = el('fliksRenumberAll'); button.disabled = true;
    result.innerHTML = '';
    const found = [];
    let failed = 0;
    try {
      for (const [index, row] of series.entries()) {
        say(`Prüfe ${index + 1} von ${series.length}: ${row.title} …`);
        try {
          const plan = await apiFetch(`${renumberUrl}/${row.id}`, {timeoutMs: 180000});
          if (plan.changes.length) found.push(plan);
        } catch (error) { failed += 1; }
      }
      say(`${series.length} Serien geprüft${failed ? `, ${failed} nicht prüfbar` : ''}. ` +
        (found.length ? `${found.length} mit Dateien zum Umbenennen:` : 'Alle Dateien passen schon zu Fliks.'));
      result.innerHTML = found.map(plan => `<div class="action-row"><span>${esc(plan.title)}: ${plan.changes.length} Datei(en)</span>
        <button type="button" class="btn btn-secondary" data-renumber="${plan.media_id}">Vorschau</button></div>`).join('');
      result.querySelectorAll('[data-renumber]').forEach(node => node.addEventListener('click', () => {
        el('fliksRenumberSeries').value = node.dataset.renumber;
        preview(node.dataset.renumber).catch(error => say(error.message));
      }));
    } finally { button.disabled = false; }
  });

  loadSeries();
})();
