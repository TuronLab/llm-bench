// Minimal dependency-free .xlsx writer: one sheet, a styled header, a frozen pane, merged
// ranges and per-row top/bottom border weights (used to separate groups of rows).

const encoder = new TextEncoder();
const HEADER_FILL = "FF1F3864"; // same navy as the reference workbook
const GRID_COLOR = "FFBFBFBF";
const EDGE_STYLES = {
  grid: { style: "thin", color: GRID_COLOR },
  medium: { style: "medium", color: "FF000000" },
  double: { style: "double", color: "FF000000" },
};
const BUILTIN_FORMATS = { General: 0, "0": 1, "0.00": 2 };
const FIRST_CUSTOM_FORMAT_ID = 164;

const escapeXml = (text) => String(text)
  // eslint-disable-next-line no-control-regex
  .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, "")
  .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

export function columnName(index) {
  let name = "";
  for (let n = index + 1; n > 0; n = Math.floor((n - 1) / 26)) name = String.fromCharCode(65 + ((n - 1) % 26)) + name;
  return name;
}

// ---- styles -------------------------------------------------------------------------
function createStyleRegistry() {
  const customFormats = [];
  const formatId = (code) => {
    if (code in BUILTIN_FORMATS) return BUILTIN_FORMATS[code];
    if (!customFormats.includes(code)) customFormats.push(code);
    return FIRST_CUSTOM_FORMAT_ID + customFormats.indexOf(code);
  };
  const borders = [];
  const borderId = (top, bottom) => {
    const key = `${top}|${bottom}`;
    if (!borders.includes(key)) borders.push(key);
    return borders.indexOf(key);
  };
  const styles = [];
  // A style is { header, format, top, bottom, wrap }; identical ones share one <xf>.
  const styleId = (style) => {
    const record = {
      header: !!style.header, format: formatId(style.format || "General"),
      border: borderId(style.top || "grid", style.bottom || "grid"), wrap: !!style.wrap, center: !!style.center,
    };
    const key = JSON.stringify(record);
    const known = styles.findIndex((item) => item.key === key);
    if (known >= 0) return known;
    styles.push({ key, ...record });
    return styles.length - 1;
  };
  styleId({ header: false }); // index 0 is the default style

  const edge = (tag, kind) => {
    const { style, color } = EDGE_STYLES[kind];
    return `<${tag} style="${style}"><color rgb="${color}"/></${tag}>`;
  };
  const toXml = () => `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="${customFormats.length}">${customFormats.map((code, i) => `<numFmt numFmtId="${FIRST_CUSTOM_FORMAT_ID + i}" formatCode="${escapeXml(code)}"/>`).join("")}</numFmts>
<fonts count="2"><font><sz val="10"/><name val="Arial"/><family val="2"/></font><font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Arial"/><family val="2"/></font></fonts>
<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="${HEADER_FILL}"/></patternFill></fill></fills>
<borders count="${borders.length}">${borders.map((key) => {
    const [top, bottom] = key.split("|");
    return `<border>${edge("left", "grid")}${edge("right", "grid")}${edge("top", top)}${edge("bottom", bottom)}<diagonal/></border>`;
  }).join("")}</borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="${styles.length}">${styles.map((s) => `<xf numFmtId="${s.format}" fontId="${s.header ? 1 : 0}" fillId="${s.header ? 2 : 0}" borderId="${s.border}" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment ${s.header ? 'horizontal="center" vertical="center"' : `vertical="${s.center ? "center" : "top"}"`}${s.header || s.wrap ? ' wrapText="1"' : ""}/></xf>`).join("")}</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>`;
  return { styleId, toXml };
}

// ---- sheet --------------------------------------------------------------------------
function cellXml(ref, value, style) {
  if (typeof value === "number" && Number.isFinite(value)) return `<c r="${ref}" s="${style}"><v>${value}</v></c>`;
  if (value === null || value === undefined || value === "") return `<c r="${ref}" s="${style}"/>`;
  return `<c r="${ref}" s="${style}" t="inlineStr"><is><t xml:space="preserve">${escapeXml(value)}</t></is></c>`;
}

// columns: [{ header, width, format?, wrap?, center? }]; rows: [{ cells: [...], top?, bottom?, height? }] where
// top/bottom are "grid" | "medium" | "double"; merges: ["A2:A6", ...] (cell ranges to merge).
function sheetXml({ columns, rows, frozenColumns, merges }, registry) {
  const lastColumn = columnName(columns.length - 1);
  const headerRow = `<row r="1" ht="54" customHeight="1">${columns.map((column, i) => cellXml(`${columnName(i)}1`, column.header, registry.styleId({ header: true }))).join("")}</row>`;
  const dataRows = rows.map((row, index) => {
    const r = index + 2;
    return `<row r="${r}"${row.height ? ` ht="${row.height}" customHeight="1"` : ""}>${columns.map((column, i) => cellXml(`${columnName(i)}${r}`, row.cells[i], registry.styleId({ format: column.format, wrap: column.wrap, center: column.center, top: row.top, bottom: row.bottom }))).join("")}</row>`;
  }).join("");
  const pane = `<pane xSplit="${frozenColumns}" ySplit="1" topLeftCell="${columnName(frozenColumns)}2" activePane="bottomRight" state="frozen"/>`;
  return `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<dimension ref="A1:${lastColumn}${rows.length + 1}"/>
<sheetViews><sheetView workbookViewId="0" tabSelected="1">${pane}</sheetView></sheetViews>
<sheetFormatPr defaultRowHeight="15"/>
<cols>${columns.map((column, i) => `<col min="${i + 1}" max="${i + 1}" width="${column.width || 12}" customWidth="1"/>`).join("")}</cols>
<sheetData>${headerRow}${dataRows}</sheetData>
${merges.length ? `<mergeCells count="${merges.length}">${merges.map((range) => `<mergeCell ref="${range}"/>`).join("")}</mergeCells>` : ""}
</worksheet>`;
}

// ---- zip (stored, no compression) ---------------------------------------------------
const CRC_TABLE = Array.from({ length: 256 }, (_, n) => {
  let c = n;
  for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  return c >>> 0;
});
const crc32 = (bytes) => {
  let crc = 0xffffffff;
  for (const byte of bytes) crc = CRC_TABLE[(crc ^ byte) & 0xff] ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
};

function zip(files) {
  const chunks = [];
  const central = [];
  let offset = 0;
  files.forEach(({ name, content }) => {
    const nameBytes = encoder.encode(name);
    const data = encoder.encode(content);
    const crc = crc32(data);
    const local = new DataView(new ArrayBuffer(30));
    [[0, 0x04034b50, 4], [4, 20, 2], [6, 0x0800, 2], [8, 0, 2], [10, 0, 2], [12, 0x21, 2], [14, crc, 4], [18, data.length, 4], [22, data.length, 4], [26, nameBytes.length, 2], [28, 0, 2]]
      .forEach(([at, value, size]) => (size === 4 ? local.setUint32(at, value, true) : local.setUint16(at, value, true)));
    chunks.push(new Uint8Array(local.buffer), nameBytes, data);
    const entry = new DataView(new ArrayBuffer(46));
    [[0, 0x02014b50, 4], [4, 20, 2], [6, 20, 2], [8, 0x0800, 2], [10, 0, 2], [12, 0, 2], [14, 0x21, 2], [16, crc, 4], [20, data.length, 4], [24, data.length, 4], [28, nameBytes.length, 2], [30, 0, 2], [32, 0, 2], [34, 0, 2], [36, 0, 2], [38, 0, 4], [42, offset, 4]]
      .forEach(([at, value, size]) => (size === 4 ? entry.setUint32(at, value, true) : entry.setUint16(at, value, true)));
    central.push(new Uint8Array(entry.buffer), nameBytes);
    offset += 30 + nameBytes.length + data.length;
  });
  const centralSize = central.reduce((sum, part) => sum + part.length, 0);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true);
  end.setUint16(8, files.length, true);
  end.setUint16(10, files.length, true);
  end.setUint32(12, centralSize, true);
  end.setUint32(16, offset, true);
  return new Blob([...chunks, ...central, new Uint8Array(end.buffer)], { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" });
}

export function buildXlsx({ sheetName, columns, rows, frozenColumns = 0, merges = [] }) {
  const registry = createStyleRegistry();
  const sheet = sheetXml({ columns, rows, frozenColumns, merges }, registry); // registers styles; must precede styles.xml
  const xml = (body) => `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n${body}`;
  return zip([
    { name: "[Content_Types].xml", content: xml('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>') },
    { name: "_rels/.rels", content: xml('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>') },
    { name: "xl/workbook.xml", content: xml(`<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="${escapeXml(sheetName)}" sheetId="1" r:id="rId1"/></sheets></workbook>`) },
    { name: "xl/_rels/workbook.xml.rels", content: xml('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>') },
    { name: "xl/styles.xml", content: registry.toXml() },
    { name: "xl/worksheets/sheet1.xml", content: sheet },
  ]);
}

export function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}
