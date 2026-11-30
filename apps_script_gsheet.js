/**
 * Google Apps Script Webhook for "Journal_auto" (⚡ TRADES tab)
 * -------------------------------------------------------------
 * Tailored to your existing Journal_auto Google Sheet columns & formulas.
 *
 * Setup (60 seconds):
 * 1. Open your "Journal_auto" Google Sheet:
 *    https://docs.google.com/spreadsheets/d/1tmNEhgaW0B8fZHoxmKouW2m5-jReWgz3vt9qEGIvoQ4/edit
 * 2. Go to Extensions -> Apps Script.
 * 3. Delete any code in Code.gs and paste this entire file.
 * 4. Replace "CHANGE_ME_SECRET" below with a secret phrase you choose
 *    (and save the exact same value as GSHEET_WEBHOOK_SECRET in GitHub Secrets).
 * 5. Click Deploy -> New deployment -> Select type: Web app
 *    - Execute as: Me
 *    - Who has access: Anyone
 * 6. Authorize when prompted, copy the Web app URL, and save it as
 *    GSHEET_WEBHOOK_URL in GitHub Secrets.
 */

const WEBHOOK_SECRET = "CHANGE_ME_SECRET";
const SHEET_NAME = "⚡ TRADES";
const DATA_START_ROW = 7;

// Column indices (1-based) in "⚡ TRADES"
const COL = {
  DATE: 2,          // B
  MARKET: 3,        // C
  INSTRUMENT: 4,    // D
  DIRECTION: 5,     // E
  SESSION: 6,       // F
  STRIKE: 7,        // G
  QTY: 9,           // I
  ENTRY_PRICE: 10,  // J
  SL: 11,           // K
  EXIT_PRICE: 12,   // L
  GROSS_PNL: 13,    // M (formula)
  CHARGES: 14,      // N
  NET_PNL: 15,      // O (formula)
  R_MULT: 16,       // P (formula)
  RESULT: 17,       // Q (formula)
  NOTES: 28,        // AB
  ENTRY_TIME: 29,   // AC
  EXIT_TIME: 30,    // AD
  TRADE_KEY: 31,    // AE (deduplication key)
};

function doGet() {
  return jsonOut({ ok: true, status: "Journal_auto Kotak Webhook Active" });
}

function doPost(e) {
  const lock = LockService.getScriptLock();
  lock.waitLock(15000);
  try {
    const payload = JSON.parse((e && e.postData && e.postData.contents) || "{}");
    if (WEBHOOK_SECRET && payload.secret !== WEBHOOK_SECRET) {
      return jsonOut({ ok: false, error: "Unauthorized" });
    }

    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const sheet = ss.getSheetByName(SHEET_NAME) || ss.getSheets()[0];

    const tz = ss.getSpreadsheetTimeZone() || "Asia/Kolkata";
    const maxRow = Math.max(sheet.getLastRow(), DATA_START_ROW);
    const numRows = maxRow - DATA_START_ROW + 1;
    const existingData = sheet
      .getRange(DATA_START_ROW, 1, numRows, COL.TRADE_KEY)
      .getValues();

    const existingKeys = new Set();
    let nextEmptyRow = maxRow + 1;
    let foundEmpty = false;

    for (let i = 0; i < existingData.length; i++) {
      const row = existingData[i];
      const dateCell = row[COL.DATE - 1];
      if (!dateCell || String(dateCell).trim() === "") {
        if (!foundEmpty) {
          nextEmptyRow = DATA_START_ROW + i;
          foundEmpty = true;
        }
        continue;
      }

      const explicitKey = String(row[COL.TRADE_KEY - 1] || "").trim();
      if (explicitKey) {
        existingKeys.add(explicitKey);
      }

      const dateStr =
        dateCell instanceof Date
          ? Utilities.formatDate(dateCell, tz, "yyyy-MM-dd")
          : String(dateCell).trim();
      const strikeStr = String(row[COL.STRIKE - 1] || "").trim();
      const qtyStr = String(row[COL.QTY - 1] || "").trim();
      const entryTm = formatTimeCell(row[COL.ENTRY_TIME - 1], tz);
      const exitTm = formatTimeCell(row[COL.EXIT_TIME - 1], tz);
      if (dateStr && strikeStr && entryTm) {
        existingKeys.add(`${dateStr}|${strikeStr}|${qtyStr}|${entryTm}|${exitTm}`);
      }
    }

    const trades = Array.isArray(payload.trades) ? payload.trades : [];
    let written = 0;
    let skipped = 0;

    trades.forEach((t) => {
      const explicitKey = String(t.trade_key || "").trim();
      const fallbackKey = `${t.date || ""}|${t.strike_contract || t.symbol || ""}|${
        t.qty ?? ""
      }|${t.entry_time || ""}|${t.exit_time || ""}`;

      if (
        (explicitKey && existingKeys.has(explicitKey)) ||
        existingKeys.has(fallbackKey)
      ) {
        skipped += 1;
        return;
      }
      if (explicitKey) existingKeys.add(explicitKey);
      existingKeys.add(fallbackKey);

      const r = nextEmptyRow;
      nextEmptyRow += 1;

      const parsedDate = parseIsoDate(t.date);
      if (parsedDate) {
        const dc = sheet.getRange(r, COL.DATE);
        dc.setValue(parsedDate);
        dc.setNumberFormat("dd-mmm-yyyy");
      } else {
        sheet.getRange(r, COL.DATE).setValue(t.date || "");
      }

      sheet.getRange(r, COL.MARKET).setValue(t.market || "");
      sheet.getRange(r, COL.INSTRUMENT).setValue(t.instrument || "Option");
      sheet.getRange(r, COL.DIRECTION).setValue(t.sheet_direction || "");
      sheet.getRange(r, COL.SESSION).setValue(t.session || "");
      sheet.getRange(r, COL.STRIKE).setValue(t.strike_contract || t.symbol || "");
      sheet.getRange(r, COL.QTY).setValue(t.qty ?? "");
      sheet.getRange(r, COL.ENTRY_PRICE).setValue(t.entry_price ?? "");
      if (t.sl_price !== "" && t.sl_price !== null && t.sl_price !== undefined) {
        sheet.getRange(r, COL.SL).setValue(t.sl_price);
      }
      sheet.getRange(r, COL.EXIT_PRICE).setValue(t.exit_price ?? "");
      sheet.getRange(r, COL.CHARGES).setValue(t.total_charges ?? "");

      // Preserve existing template formulas in M, O, P, Q; fill only if blank.
      if (!sheet.getRange(r, COL.GROSS_PNL).getFormula()) {
        sheet
          .getRange(r, COL.GROSS_PNL)
          .setFormula(
            `=IF(OR(J${r}="",L${r}="",I${r}=""),"",IF(E${r}="Short",(J${r}-L${r})*I${r},(L${r}-J${r})*I${r}))`
          );
      }
      if (!sheet.getRange(r, COL.NET_PNL).getFormula()) {
        sheet.getRange(r, COL.NET_PNL).setFormula(`=IF(M${r}="","",M${r}-N${r})`);
      }
      if (!sheet.getRange(r, COL.R_MULT).getFormula()) {
        sheet
          .getRange(r, COL.R_MULT)
          .setFormula(
            `=IF(OR(M${r}="",K${r}="",J${r}="",I${r}=""),"",IF(AND(M${r}>0,K${r}>=J${r}),"Check SL",IFERROR(M${r}/ABS((J${r}-K${r})*I${r}),0)))`
          );
      }
      if (!sheet.getRange(r, COL.RESULT).getFormula()) {
        sheet
          .getRange(r, COL.RESULT)
          .setFormula(`=IF(M${r}="","",IF(M${r}>0,"Win",IF(M${r}<0,"Loss","BE")))`);
      }

      if (t.note) {
        sheet.getRange(r, COL.NOTES).setValue(t.note);
      }
      sheet.getRange(r, COL.ENTRY_TIME).setValue(t.entry_time || "");
      sheet.getRange(r, COL.EXIT_TIME).setValue(t.exit_time || "");
      sheet.getRange(r, COL.TRADE_KEY).setValue(explicitKey);
      written += 1;
    });

    return jsonOut({ ok: true, written: written, skipped: skipped });
  } catch (err) {
    return jsonOut({ ok: false, error: String(err) });
  } finally {
    lock.releaseLock();
  }
}

function parseIsoDate(isoStr) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(isoStr || "").trim());
  if (!m) return null;
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
}

function formatTimeCell(val, tz) {
  if (!val) return "";
  if (val instanceof Date) {
    return Utilities.formatDate(val, tz, "HH:mm:ss");
  }
  return String(val).trim();
}

function jsonOut(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(
    ContentService.MimeType.JSON
  );
}
