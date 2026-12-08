import fs from "node:fs/promises";
import path from "node:path";
import { SpreadsheetFile, Workbook } from "@oai/artifact-tool";

const [dataPath, workbookPath, previewDirectory] = process.argv.slice(2);
const data = JSON.parse(await fs.readFile(dataPath, "utf8"));
const workbook = Workbook.create();

const ink = "#233B50";
const blue = "#336B87";
const neutral = "#F2F2F2";
const font = "Helvetica Neue";
const dateFormat = "yyyy-mm-dd hh:mm";
const numberFormat = '[>=0.00001]0.00000000;[<=-0.00001]-0.00000000;0.0000E+00';
const percentFormat = "0.0000%";
const statusStyles = {
  "已完成": { fill: "#E8F3EE", font: { color: "#266448", bold: true } },
  "达标": { fill: "#E8F3EE", font: { color: "#266448", bold: true } },
  "进行中": { fill: "#E9F3F9", font: { color: "#235A7C", bold: true } },
  "待完成": { fill: "#F3F4F6", font: { color: "#4B5966" } },
  "不可判定": { fill: "#FFF3D9", font: { color: "#805416", bold: true } },
  "受阻": { fill: "#FCEAEA", font: { color: "#942F3A", bold: true } },
  "超差": { fill: "#FCEAEA", font: { color: "#942F3A", bold: true } },
};

function formatFont(range, extra = {}) {
  range.format.font = { name: font, size: 10, color: ink, ...extra };
}

function prepareSheet(name, title, widths, firstRow, lastRow) {
  const sheet = workbook.worksheets.add(name);
  const width = widths.length;
  const block = sheet.getRangeByIndexes(1, 1, lastRow - 1, width);
  sheet.showGridLines = false;
  formatFont(block);
  block.format.verticalAlignment = "center";
  block.format.rowHeight = 14;
  sheet.getRange("A:A").format.columnWidth = 2.83203125;
  widths.forEach((value, index) => {
    sheet.getRangeByIndexes(1, index + 1, lastRow - 1, 1).format.columnWidth = value;
  });
  sheet.getRange("B2").values = [[title]];
  formatFont(sheet.getRange("B2"), { size: 14, bold: true });
  const titleRow = sheet.getRangeByIndexes(1, 1, 1, width);
  titleRow.format.rowHeight = 21;
  titleRow.format.borders = { bottom: { style: "thin", color: "#B9CCD7" } };
  sheet.getRange("B3").values = [[name]];
  formatFont(sheet.getRange("B3"), { color: blue });
  sheet.getRange(`A${firstRow}`).values = [["x"]];
  formatFont(sheet.getRange(`A${firstRow}`), { color: "#A0AEB8" });
  return sheet;
}

function writeTable(sheet, name, headerRow, labels, records) {
  const container = sheet.getRangeByIndexes(headerRow - 1, 1, records.length + 1, labels.length);
  container.values = [labels, ...records];
  if (records.length) {
    const table = sheet.tables.add(container.address.split("!").pop(), true, name);
    table.style = "TableStyleLight1";
    table.showFilterButton = true;
  }
  const headings = sheet.getRangeByIndexes(headerRow - 1, 1, 1, labels.length);
  headings.format.fill = neutral;
  headings.format.horizontalAlignment = "center";
  formatFont(headings, { bold: true });
  headings.format.borders = { bottom: { style: "thin", color: "#B9CCD7" } };
}

function styleStatus(sheet, column, start, end, choices) {
  const cells = sheet.getRange(`${column}${start}:${column}${end}`);
  cells.format.horizontalAlignment = "center";
  for (const label of choices) {
    cells.conditionalFormats.addCustom(`=$${column}${start}="${label}"`, statusStyles[label]);
  }
}

function formatValues(sheet, columns, first, last, format) {
  for (const column of columns) {
    const values = sheet.getRange(`${column}${first}:${column}${last}`);
    values.setNumberFormat(format);
    values.format.horizontalAlignment = "right";
  }
}

const overviewHeader = 11;
const overviewEnd = overviewHeader + data.overview.length;
const overview = prepareSheet("算例总览", "SOLIDWORKS 仿真实验台账", [31, 13, 21, 13, 25, 12, 39, 34, 29],
  overviewHeader, overviewEnd);
overview.getRange("B5").values = [[`${data.dataset} 发布目录`]];
formatFont(overview.getRange("B5"), { color: blue, underline: "single" });
overview.getRange("A6").values = [["x"]];
formatFont(overview.getRange("A6"), { color: "#A0AEB8" });
overview.getRange("B6:F6").values = [["算例总数", "已完成", "进行中", "待完成", "受阻"]];
overview.getRange("H6").values = [["刷新时间（北京时间）"]];
overview.getRange("H7").values = [[data.updated]];
overview.getRange("H7").setNumberFormat(dateFormat);
overview.getRange("B6:F6").format.fill = neutral;
formatFont(overview.getRange("B6:F7"), { bold: true });
formatFont(overview.getRange("H6"), { bold: true });
const bodyStart = overviewHeader + 1;
const countRange = `$C$${bodyStart}:$C$${overviewEnd}`;
overview.getRange("B7:F7").formulas = [[`=COUNTA(B${bodyStart}:B${overviewEnd})`,
  ...["C", "D", "E", "F"].map(column => `=COUNTIFS(${countRange},${column}6)`)]];
overview.getRange("B7:F7").setNumberFormat("0");
overview.getRange("B6:F7").format.horizontalAlignment = "center";
overview.getRange("B9").values = [["评测和沉淀落账后计为完成。"]];
formatFont(overview.getRange("B9"), { italic: true, color: blue });
overview.getRange("H9").values = [["复跑以最近一次进度显示。"]];
formatFont(overview.getRange("H9"), { italic: true, color: blue });
writeTable(overview, "ExperimentQueue", overviewHeader,
  ["算例 ID", "状态", "当前阶段", "最近评测", "最近记录（北京时间）", "记录次数", "最近批次", "仿真类型", "算例系列"],
  data.overview.map(row => [row.id, row.status, row.stage, row.verdict ?? null, row.time, row.attempts,
    row.batch ?? null, row.physics, row.family]));
formatValues(overview, ["F"], bodyStart, overviewEnd, dateFormat);
formatValues(overview, ["G"], bodyStart, overviewEnd, "0");
styleStatus(overview, "C", bodyStart, overviewEnd, ["已完成", "进行中", "待完成", "受阻"]);
styleStatus(overview, "E", bodyStart, overviewEnd, ["达标", "超差", "不可判定"]);
formatFont(overview.getRange(`H${bodyStart}:H${overviewEnd}`), { color: blue, underline: "single" });
overview.freezePanes.freezeRows(overviewHeader);

const resultHeader = 6;
const resultStart = resultHeader + 1;
const resultEnd = resultHeader + data.results.length;
const results = prepareSheet("实验结果", "仿真工况与指标结果",
  [31, 17, 26, 10, 16, 16, 13, 13, 13, 13, 14, 15, 16, 25, 39, 10, 14, 14, 58, 14],
  resultHeader, Math.max(resultEnd, resultStart));
results.getRange("B5").values = [["同一实验可含多项指标。"]];
formatFont(results.getRange("B5"), { italic: true, color: blue });
writeTable(results, "ExperimentResults", resultHeader, ["算例 ID", "工况", "指标", "单位", "实验值", "参考值", "相对偏差",
  "相对容差", "绝对容差", "结论", "网格（mm）", "相邻网格变化", "反力残差（N）", "记录时间（北京时间）",
  "批次", "尝试", "代码沉淀", "技能沉淀", "备注", "证据"], data.results.map(row => [row.id, row.study ?? null,
  row.metric ?? null, row.unit ?? null, row.actual ?? null, row.reference ?? null, null, row.relativeTolerance ?? null,
  row.absoluteTolerance ?? null, row.verdict || null, row.mesh ?? null, row.meshChange ?? null, row.reactionResidual ?? null,
  row.time ?? null, row.batch, row.attempt ?? null, row.code || null, row.skill || null, row.note || null, "查看记录"]));
if (data.results.length) {
  const errors = results.getRange(`H${resultStart}:H${resultEnd}`);
  errors.formulas = data.results.map((row, index) => {
    if (row.skipRelativeComparison || row.actual == null || row.reference == null) return [null];
    const cell = resultStart + index;
    const actual = row.compareMagnitudes ? `ABS(F${cell})` : `F${cell}`;
    const reference = row.compareMagnitudes ? `ABS(G${cell})` : `G${cell}`;
    const denominator = row.errorDenominator ?? reference;
    return [`=IFERROR(ABS((${actual}-${reference})/(${denominator})),"n.a.")`];
  });
  formatValues(results, ["F", "G", "J", "N"], resultStart, resultEnd, numberFormat);
  formatValues(results, ["H", "I", "M"], resultStart, resultEnd, percentFormat);
  formatValues(results, ["L"], resultStart, resultEnd, "0.00");
  formatValues(results, ["O"], resultStart, resultEnd, dateFormat);
  formatValues(results, ["Q"], resultStart, resultEnd, "0");
  styleStatus(results, "K", resultStart, resultEnd, ["达标", "超差", "不可判定"]);
  formatFont(results.getRange(`U${resultStart}:U${resultEnd}`), { color: blue, underline: "single" });
} else {
  results.getRange(`B${resultStart}`).values = [["暂无实验记录"]];
}
results.freezePanes.freezeRows(resultHeader);
results.freezePanes.freezeColumns(2);

const hasSourceRecords = Boolean(data.source_records?.length);
if (data.results.length) {
  const textColumns = hasSourceRecords
    ? [["C", "study", 29], ["D", "metric", 43], ["T", "note", 67]]
    : [["T", "note", 58]];
  for (const [column, , width] of textColumns) {
    results.getRange(`${column}6:${column}${resultEnd}`).format.columnWidth = width;
    results.getRange(`${column}${resultStart}:${column}${resultEnd}`).format.wrapText = true;
  }
  for (const [index, record] of data.results.entries()) {
    // Column widths are expressed in Latin glyphs. CJK annotations commonly
    // occupy two such glyphs and can contain explicit line breaks.
    const lines = textColumns.map(([, key, width]) => String(record[key] ?? "").split("\n")
      .reduce((total, line) => {
        const glyphs = Array.from(line).reduce((count, char) => count + (char.codePointAt(0) > 255 ? 2 : 1), 0);
        return total + Math.max(1, Math.ceil(glyphs / (width - 2)));
      }, 0));
    const row = resultStart + index;
    const lineCount = Math.max(...lines);
    if (lineCount > 1 || hasSourceRecords) {
      results.getRange(`B${row}:U${row}`).format.rowHeight = lineCount * 15;
    }
  }
}

let sourceSheet;
if (hasSourceRecords) {
  overview.getRange("B9").values = [["已完成按验封、评测和沉淀均结案统计。"]];
  overview.getRange("H9").values = [["试件配对依据与缺项见「发布证据」。"]];
  const records = data.source_records;
  const lastRow = 6 + records.length;
  sourceSheet = prepareSheet("发布证据", "原始文件与试件配对", [41, 23, 18, 30, 14, 14, 18, 70], 6, lastRow);
  sourceSheet.getRange("B5").values = [["文件名链接到原件。图读估值、色标范围和带单位的标注分别登记。"]];
  writeTable(sourceSheet, "PublishedEvidence", 6,
    ["原始文件", "试件", "配对状态", "指标或用途", "数值或下限", "上限", "单位", "取值依据与限制"],
    records.map(row => [row.filename, row.specimen, row.status, row.quantity, row.value ?? null,
      row.upper ?? null, row.unit ?? null, row.note]));
  formatFont(sourceSheet.getRange(`B7:B${lastRow}`), { color: blue, underline: "single" });
  sourceSheet.getRange(`I7:I${lastRow}`).format.wrapText = true;
  sourceSheet.getRange(`B7:I${lastRow}`).format.rowHeight = 30;
  sourceSheet.freezePanes.freezeRows(6);
}

workbook.recalculate();
const expectedTotals = [data.overview.length,
  ...["已完成", "进行中", "待完成", "受阻"].map(status => data.overview.filter(row => row.status === status).length)];
const totals = overview.getRange("B7:F7").values[0];
if (expectedTotals.some((value, index) => value !== totals[index])) {
  throw new Error(`Workbook status counts differ from the source: ${JSON.stringify(totals)}`);
}
if (previewDirectory) {
  await fs.mkdir(previewDirectory, { recursive: true });
  for (const [sheet, range, name] of [
    [overview, "A1:J24", "overview.png"],
    [results, "A1:K17", "results-values.png"],
    [results, "L5:U17", "results-evidence.png"],
    ...(sourceSheet ? [[sourceSheet, "A1:I16", "sources.png"]] : []),
  ]) {
    const preview = await workbook.render({ sheetName: sheet.name, range, scale: 1, format: "png" });
    await fs.writeFile(path.join(previewDirectory, name), new Uint8Array(await preview.arrayBuffer()));
  }
  const check = await workbook.inspect({ kind: "region", sheetId: overview.name, range: "B6:F7", maxChars: 1500 });
  await fs.writeFile(path.join(previewDirectory, "overview-check.ndjson"), check.ndjson);
}
const xlsx = await SpreadsheetFile.exportXlsx(workbook);
await xlsx.save(workbookPath);
