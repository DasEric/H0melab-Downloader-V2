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
})();
