const CHANNEL_ID = '3564817';
const READ_API_KEY = 'LGO1LVD0YXNHHYOO'; // Leave '' if public
const SHEET_NAME = 'ThingSpeakAirData';

// ThingSpeak columns 1-7 (matches code_ui_hub.py THINGSPEAK_SENSOR_FIELDS; field 8 is sensor MACs)
const FIELD_NUMBERS = [1, 2, 3, 4, 5, 6, 7];
const FIELD_META = {
  1: { name: 'name', unit: '' },
  2: { name: 'TVOC', unit: 'ppb' },
  3: { name: 'eCO2', unit: 'ppm' },
  4: { name: 'AQI', unit: '1-5' },
  5: { name: 'PM 1.0', unit: 'µg/m³' },
  6: { name: 'PM 2.5', unit: 'µg/m³' },
  7: { name: 'PM 10', unit: 'µg/m³' },
};

// Trigger & rate-limit settings
const UPDATE_INTERVAL_MINUTES = 5; // Valid Apps Script values: 1, 5, 10, 15, 30
const THINGSPEAK_MAX_RESULTS = 8000; // ThingSpeak API max entries per request
const MAX_PAGES_PER_RUN = 5; // Safety cap to avoid rate limits / 6-min GAS timeout
const PAGE_DELAY_MS = 1000; // Polite pause between paginated requests
const SKIP_EMPTY_SENSOR_ROWS = true; // Skip entries where fields 1-7 are all null (e.g. field8 MAC-only rows)

const PROP_LAST_ENTRY_ID = 'THINGSPEAK_LAST_ENTRY_ID';
const PROP_LAST_TIMESTAMP = 'THINGSPEAK_LAST_TIMESTAMP';

/**
 * Main sync function (run manually or via the 5-minute time-driven trigger).
 * Performs a full paginated sync on first run (or if sheet/channel parity is lost),
 * and a single lightweight incremental request on subsequent runs to stay well
 * below ThingSpeak and Apps Script rate limits.
 */
function updateThingSpeakSheetAndChart() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) {
    Logger.log('Another ThingSpeak sync is already running; skipping this cycle.');
    return;
  }

  try {
    syncThingSpeak_(false);
  } finally {
    lock.releaseLock();
  }
}

/**
 * Forces a full rebuild of the sheet from all available ThingSpeak records
 * in fields 1-7 to guarantee complete parity.
 */
function fullResyncThingSpeakSheet() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) {
    Logger.log('Another ThingSpeak sync is already running; try again shortly.');
    return;
  }

  try {
    syncThingSpeak_(true);
  } finally {
    lock.releaseLock();
  }
}

/**
 * Run this function ONCE from the Apps Script editor to install the automatic
 * time-driven trigger (every UPDATE_INTERVAL_MINUTES minutes).
 * Safely replaces any existing trigger for updateThingSpeakSheetAndChart.
 */
function setupAutoUpdateTrigger() {
  removeAutoUpdateTrigger();
  ScriptApp.newTrigger('updateThingSpeakSheetAndChart')
    .timeBased()
    .everyMinutes(UPDATE_INTERVAL_MINUTES)
    .create();
  Logger.log(`Installed trigger: updateThingSpeakSheetAndChart every ${UPDATE_INTERVAL_MINUTES} minutes.`);
}

/**
 * Removes all automatic triggers for updateThingSpeakSheetAndChart.
 */
function removeAutoUpdateTrigger() {
  const triggers = ScriptApp.getProjectTriggers();
  triggers.forEach(trigger => {
    if (trigger.getHandlerFunction() === 'updateThingSpeakSheetAndChart') {
      ScriptApp.deleteTrigger(trigger);
    }
  });
}

function syncThingSpeak_(forceFullSync) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = ss.getSheetByName(SHEET_NAME);
  if (!sheet) {
    sheet = ss.insertSheet(SHEET_NAME);
  }

  const props = PropertiesService.getScriptProperties();
  const savedEntryId = parseInt(props.getProperty(PROP_LAST_ENTRY_ID) || '0', 10);
  const savedTimestamp = props.getProperty(PROP_LAST_TIMESTAMP) || '';
  const expectedColCount = 1 + FIELD_NUMBERS.length; // Timestamp + fields 1..7

  // Check if we can safely do an incremental 1-request update or need a full sync for parity
  const sheetHasValidData =
    sheet.getLastRow() >= 2 &&
    sheet.getLastColumn() === expectedColCount;
  const doFullSync = forceFullSync || !sheetHasValidData || !savedEntryId || !savedTimestamp;

  let channel;
  let feeds = [];

  if (doFullSync) {
    const result = fetchAllFeeds_();
    if (!result) return; // Rate-limited or transient HTTP error; retry on next trigger
    channel = result.channel;
    feeds = result.feeds;
  } else {
    const result = fetchIncrementalFeeds_(savedTimestamp, savedEntryId);
    if (!result) return;
    channel = result.channel;
    feeds = result.feeds;

    // Detect if the ThingSpeak channel was cleared/reset since our last sync
    const remoteLastEntryId = Number(channel && channel.last_entry_id) || 0;
    if (remoteLastEntryId > 0 && remoteLastEntryId < savedEntryId) {
      Logger.log('ThingSpeak channel entry_id decreased (channel reset detected); performing full resync.');
      const fullResult = fetchAllFeeds_();
      if (!fullResult) return;
      channel = fullResult.channel;
      feeds = fullResult.feeds;
      writeFullSheet_(sheet, channel, feeds, props);
      updateChart_(sheet, channel);
      return;
    }
  }

  if (doFullSync) {
    writeFullSheet_(sheet, channel, feeds, props);
    updateChart_(sheet, channel);
    return;
  }

  // Incremental update: refresh headers in case field labels changed, then append new rows
  const headers = buildHeaders_(channel);
  sheet.getRange(1, 1, 1, headers.length).setValues([headers]);

  if (feeds.length === 0) {
    Logger.log('No new ThingSpeak records since entry_id ' + savedEntryId);
    return;
  }

  const newRows = feedsToRows_(feeds);
  if (newRows.length > 0) {
    const startRow = sheet.getLastRow() + 1;
    sheet.getRange(startRow, 1, newRows.length, headers.length).setValues(newRows);
    updateChart_(sheet, channel);
  }

  const latestFeed = feeds[feeds.length - 1];
  saveSyncState_(props, latestFeed.entry_id, latestFeed.created_at);
  Logger.log(`Appended ${newRows.length} new rows (up to entry_id ${latestFeed.entry_id}).`);
}

/**
 * Fetches all available ThingSpeak records by paginating backwards in chunks of 8000.
 */
function fetchAllFeeds_() {
  const byEntryId = new Map();
  let channel = null;
  let endParam = null;

  for (let page = 0; page < MAX_PAGES_PER_RUN; page++) {
    const params = { results: THINGSPEAK_MAX_RESULTS };
    if (endParam) {
      params.end = endParam;
    }

    const json = fetchThingSpeakJson_(params);
    if (!json) return null;

    if (!channel && json.channel) {
      channel = json.channel;
    }

    const batch = json.feeds || [];
    if (batch.length === 0) {
      break;
    }

    let addedThisPage = 0;
    for (let i = 0; i < batch.length; i++) {
      const f = batch[i];
      if (!byEntryId.has(f.entry_id)) {
        byEntryId.set(f.entry_id, f);
        addedThisPage++;
      }
    }

    // Fewer than 8000 results means we've reached the beginning of the channel history
    if (batch.length < THINGSPEAK_MAX_RESULTS || addedThisPage === 0) {
      break;
    }

    // Reuse the earliest entry's timestamp (inclusive) and deduplicate by entry_id
    // so records sharing the same boundary second are never skipped
    const earliestMs = new Date(batch[0].created_at).getTime();
    endParam = formatThingSpeakUtc_(new Date(earliestMs));
    Utilities.sleep(PAGE_DELAY_MS);
  }

  const allFeeds = Array.from(byEntryId.values()).sort((a, b) => a.entry_id - b.entry_id);
  return { channel: channel || {}, feeds: allFeeds };
}

/**
 * Fetches only records newer than savedEntryId starting at savedTimestamp.
 * Typically completes in a single HTTP request on a 5-minute trigger.
 */
function fetchIncrementalFeeds_(savedTimestamp, savedEntryId) {
  const byEntryId = new Map();
  let channel = null;
  let startParam = formatThingSpeakUtc_(new Date(savedTimestamp));

  for (let page = 0; page < MAX_PAGES_PER_RUN; page++) {
    const json = fetchThingSpeakJson_({
      start: startParam,
      results: THINGSPEAK_MAX_RESULTS,
    });
    if (!json) return null;

    if (!channel && json.channel) {
      channel = json.channel;
    }

    const batch = json.feeds || [];
    let addedThisPage = 0;
    for (let i = 0; i < batch.length; i++) {
      const f = batch[i];
      if (f.entry_id > savedEntryId && !byEntryId.has(f.entry_id)) {
        byEntryId.set(f.entry_id, f);
        addedThisPage++;
      }
    }

    if (batch.length < THINGSPEAK_MAX_RESULTS || addedThisPage === 0) {
      break;
    }

    const latestMs = new Date(batch[batch.length - 1].created_at).getTime();
    startParam = formatThingSpeakUtc_(new Date(latestMs));
    Utilities.sleep(PAGE_DELAY_MS);
  }

  const newFeeds = Array.from(byEntryId.values()).sort((a, b) => a.entry_id - b.entry_id);
  return { channel: channel || {}, feeds: newFeeds };
}

/**
 * Executes a ThingSpeak GET request with rate-limit / HTTP error handling.
 */
function fetchThingSpeakJson_(params) {
  const queryParts = [];
  Object.keys(params).forEach(key => {
    if (params[key] !== null && params[key] !== undefined && params[key] !== '') {
      queryParts.push(`${encodeURIComponent(key)}=${encodeURIComponent(params[key])}`);
    }
  });
  if (READ_API_KEY) {
    queryParts.push(`api_key=${encodeURIComponent(READ_API_KEY)}`);
  }

  const url = `https://api.thingspeak.com/channels/${CHANNEL_ID}/feeds.json?${queryParts.join('&')}`;
  const response = UrlFetchApp.fetch(url, { muteHttpExceptions: true });
  const status = response.getResponseCode();

  if (status === 429) {
    Logger.log('ThingSpeak rate limit hit (HTTP 429); will retry on next scheduled run.');
    return null;
  }
  if (status < 200 || status >= 300) {
    Logger.log(`ThingSpeak HTTP error ${status}: ${response.getContentText()}`);
    return null;
  }

  return JSON.parse(response.getContentText());
}

function writeFullSheet_(sheet, channel, feeds, props) {
  const headers = buildHeaders_(channel);
  const rows = feedsToRows_(feeds);

  sheet.clearContents();
  sheet.getRange(1, 1, 1, headers.length).setValues([headers]);
  if (rows.length > 0) {
    sheet.getRange(2, 1, rows.length, headers.length).setValues(rows);
  }

  if (feeds.length > 0) {
    const latestFeed = feeds[feeds.length - 1];
    saveSyncState_(props, latestFeed.entry_id, latestFeed.created_at);
    Logger.log(`Full sync complete: wrote ${rows.length} rows (up to entry_id ${latestFeed.entry_id}).`);
  } else {
    props.deleteProperty(PROP_LAST_ENTRY_ID);
    props.deleteProperty(PROP_LAST_TIMESTAMP);
    Logger.log('Full sync complete: channel has no records yet.');
  }
}

function buildHeaders_(channel) {
  const headers = ['Timestamp'];
  FIELD_NUMBERS.forEach(num => {
    const key = `field${num}`;
    const meta = FIELD_META[num] || { name: `Field ${num}`, unit: '' };
    const rawName = (channel && channel[key] && String(channel[key]).trim()) || meta.name;
    // Append the unit unless the ThingSpeak field name already includes parenthesized units
    const hasUnit = /\([^)]+\)/.test(rawName);
    const label = (!hasUnit && meta.unit) ? `${rawName} (${meta.unit})` : rawName;
    headers.push(label);
  });
  return headers;
}

function feedsToRows_(feeds) {
  const rows = [];
  for (let i = 0; i < feeds.length; i++) {
    const f = feeds[i];
    let hasAnyFieldValue = false;
    const values = FIELD_NUMBERS.map(num => {
      const raw = f[`field${num}`];
      if (raw === null || raw === undefined || raw === '') {
        return '';
      }
      hasAnyFieldValue = true;
      const parsed = Number(raw);
      return Number.isNaN(parsed) ? raw : parsed;
    });

    if (SKIP_EMPTY_SENSOR_ROWS && !hasAnyFieldValue) {
      continue;
    }

    rows.push([new Date(f.created_at), ...values]);
  }
  return rows;
}

function updateChart_(sheet, channel) {
  const lastRow = sheet.getLastRow();
  const numCols = 1 + FIELD_NUMBERS.length;
  if (lastRow < 2) {
    return;
  }

  const dataRange = sheet.getRange(1, 1, lastRow, numCols);
  const headers = buildHeaders_(channel);
  const seriesOptions = {};
  for (let i = 0; i < FIELD_NUMBERS.length; i++) {
    seriesOptions[i] = { labelInLegend: headers[i + 1] };
  }

  const legendOption = {
    position: 'right',
    textStyle: { fontSize: 12 },
  };
  const charts = sheet.getCharts();

  if (charts.length > 0) {
    const updatedChart = charts[0].modify()
      .clearRanges()
      .addRange(dataRange)
      .setNumHeaders(1)
      .setOption('legend', legendOption)
      .setOption('series', seriesOptions)
      .build();
    sheet.updateChart(updatedChart);
  } else {
    const newChart = sheet.newChart()
      .setChartType(Charts.ChartType.LINE)
      .addRange(dataRange)
      .setNumHeaders(1)
      .setPosition(2, numCols + 2, 0, 0) // Place to the right of columns A-H
      .setOption('title', (channel && channel.name) || 'ThingSpeak Air Quality Data')
      .setOption('curveType', 'function')
      .setOption('legend', legendOption)
      .setOption('series', seriesOptions)
      .setOption('width', 850)
      .setOption('height', 420)
      .build();
    sheet.insertChart(newChart);
  }
}

function saveSyncState_(props, entryId, createdAt) {
  props.setProperties({
    [PROP_LAST_ENTRY_ID]: String(entryId),
    [PROP_LAST_TIMESTAMP]: String(createdAt),
  });
}

function formatThingSpeakUtc_(date) {
  return Utilities.formatDate(date, 'UTC', 'yyyy-MM-dd HH:mm:ss');
}
