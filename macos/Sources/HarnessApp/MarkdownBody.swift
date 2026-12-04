import SwiftUI
import AppKit

/// Local native rich-text renderer: full Markdown, LaTeX math, callouts, task lists,
/// aligned tables, and syntax-highlighted code blocks. No HTML execution, remote images or web navigation.
struct MarkdownBody: View {
    let text: String
    @Environment(\.colorScheme) private var scheme

    struct Block: Identifiable, Equatable {
        let id: Int
        let kind: String
        let text: String
        var language: String = ""
        var meta: String = ""
    }

    struct ListItem: Identifiable, Equatable {
        let id: Int
        let indent: Int
        let marker: String
        let checked: Bool?
        let content: String
    }

    enum ColumnAlign: Equatable {
        case leading, center, trailing
        var frameAlignment: Alignment {
            switch self {
            case .leading: return .leading
            case .center: return .center
            case .trailing: return .trailing
            }
        }
        var textAlignment: TextAlignment {
            switch self {
            case .leading: return .leading
            case .center: return .center
            case .trailing: return .trailing
            }
        }
    }

    static func parseBlocks(_ text: String) -> [Block] {
        var result: [Block] = []
        var lines: [String] = []
        var mode = "body"
        var codeLanguage = ""
        var mathCloser = ""

        func flush(_ kind: String? = nil) {
            let effective = kind ?? mode
            if !lines.isEmpty {
                if effective == "quote" {
                    let (calloutKind, bodyText) = extractCallout(lines)
                    if let calloutKind {
                        result.append(Block(id: result.count, kind: "callout", text: bodyText, meta: calloutKind))
                    } else {
                        result.append(Block(id: result.count, kind: "quote", text: lines.joined(separator: "\n")))
                    }
                } else {
                    result.append(Block(id: result.count, kind: effective,
                                        text: lines.joined(separator: "\n"),
                                        language: effective == "code" ? codeLanguage : ""))
                }
                lines = []
            }
            if kind == nil { mode = "body"; codeLanguage = ""; mathCloser = "" }
        }

        for rawLine in text.components(separatedBy: "\n") {
            let trimmed = rawLine.trimmingCharacters(in: .whitespaces)

            // 1. Inside fenced code block
            if mode == "code" {
                if trimmed.hasPrefix("```") || trimmed.hasPrefix("~~~") {
                    flush("code"); mode = "body"; codeLanguage = ""
                } else {
                    lines.append(rawLine)
                }
                continue
            }

            // 2. Inside multi-line display math block ($$ ... $$ or \[ ... \])
            if mode == "math" {
                if trimmed == mathCloser {
                    flush("math"); mode = "body"; mathCloser = ""
                } else if trimmed.hasSuffix(mathCloser) {
                    let prefix = String(trimmed.dropLast(mathCloser.count)).trimmingCharacters(in: .whitespaces)
                    if !prefix.isEmpty { lines.append(prefix) }
                    flush("math"); mode = "body"; mathCloser = ""
                } else {
                    lines.append(rawLine)
                }
                continue
            }

            // 3. Start fenced code block
            if trimmed.hasPrefix("```") || trimmed.hasPrefix("~~~") {
                flush()
                mode = "code"
                let fence = trimmed.hasPrefix("```") ? "```" : "~~~"
                codeLanguage = trimmed.dropFirst(fence.count).trimmingCharacters(in: .whitespaces)
                continue
            }

            // 4. Display math block ($$...$$ or \[...\])
            if let singleMath = extractSingleLineDisplayMath(trimmed) {
                flush()
                result.append(Block(id: result.count, kind: "math", text: singleMath))
                continue
            }
            if trimmed == "$$" || (trimmed.hasPrefix("$$") && !trimmed.dropFirst(2).contains("$$")) {
                flush()
                mode = "math"; mathCloser = "$$"
                let rest = String(trimmed.dropFirst(2)).trimmingCharacters(in: .whitespaces)
                if !rest.isEmpty { lines.append(rest) }
                continue
            }
            if trimmed == "\\[" || (trimmed.hasPrefix("\\[") && !trimmed.contains("\\]")) {
                flush()
                mode = "math"; mathCloser = "\\]"
                let rest = String(trimmed.dropFirst(2)).trimmingCharacters(in: .whitespaces)
                if !rest.isEmpty { lines.append(rest) }
                continue
            }

            if trimmed.isEmpty {
                flush()
                continue
            }
            if isHorizontalRule(trimmed) {
                flush()
                result.append(Block(id: result.count, kind: "divider", text: ""))
                continue
            }
            if trimmed.hasPrefix("#"), trimmed.drop(while: { $0 == "#" }).first == " " {
                flush()
                result.append(Block(id: result.count, kind: "heading", text: trimmed))
                continue
            }
            if trimmed.hasPrefix("|") {
                if mode != "table" { flush(); mode = "table" }
                lines.append(trimmed)
                continue
            }
            if trimmed.hasPrefix(">") && (trimmed.count == 1 || trimmed.dropFirst().first == " ") {
                if mode != "quote" { flush(); mode = "quote" }
                let body = trimmed.count > 1 ? String(trimmed.dropFirst().drop(while: { $0 == " " })) : ""
                lines.append(body)
                continue
            }
            if parseListLine(rawLine) != nil {
                if mode != "list" { flush(); mode = "list" }
                lines.append(rawLine)
                continue
            }
            if mode != "body" { flush(); mode = "body" }
            lines.append(rawLine)
        }
        flush()
        return result
    }

    private static func extractSingleLineDisplayMath(_ trimmed: String) -> String? {
        if trimmed.hasPrefix("$$") && trimmed.hasSuffix("$$") && trimmed.count > 4 {
            let inner = String(trimmed.dropFirst(2).dropLast(2)).trimmingCharacters(in: .whitespaces)
            return inner.isEmpty ? nil : inner
        }
        if trimmed.hasPrefix("\\[") && trimmed.hasSuffix("\\]") && trimmed.count > 4 {
            let inner = String(trimmed.dropFirst(2).dropLast(2)).trimmingCharacters(in: .whitespaces)
            return inner.isEmpty ? nil : inner
        }
        return nil
    }

    private static func extractCallout(_ quoteLines: [String]) -> (String?, String) {
        guard let first = quoteLines.first?.trimmingCharacters(in: .whitespaces) else { return (nil, "") }
        let kinds = ["NOTE", "TIP", "IMPORTANT", "WARNING", "CAUTION"]
        for kind in kinds {
            let tag = "[!\(kind)]"
            if first.uppercased().hasPrefix(tag) {
                let firstRemainder = String(first.dropFirst(tag.count)).trimmingCharacters(in: .whitespaces)
                var body = Array(quoteLines.dropFirst())
                if !firstRemainder.isEmpty { body.insert(firstRemainder, at: 0) }
                return (kind, body.joined(separator: "\n"))
            }
        }
        return (nil, quoteLines.joined(separator: "\n"))
    }

    private static func isHorizontalRule(_ trimmed: String) -> Bool {
        let stripped = trimmed.replacingOccurrences(of: " ", with: "")
        guard stripped.count >= 3 else { return false }
        return stripped.allSatisfy { $0 == "-" } || stripped.allSatisfy { $0 == "*" } || stripped.allSatisfy { $0 == "_" }
    }

    static func parseListLine(_ raw: String) -> (indent: Int, marker: String, checked: Bool?, content: String)? {
        let leadingSpaces = raw.prefix(while: { $0 == " " || $0 == "\t" })
        let indent = leadingSpaces.reduce(0) { $0 + ($1 == "\t" ? 2 : 1) } / 2
        let rest = raw.dropFirst(leadingSpaces.count)
        for bullet in ["- ", "* ", "+ "] {
            if rest.hasPrefix(bullet) {
                let after = String(rest.dropFirst(bullet.count))
                if after.hasPrefix("[x] ") || after.hasPrefix("[X] ") {
                    return (indent, "", true, String(after.dropFirst(4)))
                }
                if after.hasPrefix("[ ] ") {
                    return (indent, "", false, String(after.dropFirst(4)))
                }
                let glyph = indent == 0 ? "•" : indent == 1 ? "◦" : "▪"
                return (indent, glyph, nil, after)
            }
        }
        let digits = rest.prefix(while: { $0.isNumber })
        if !digits.isEmpty && digits.count <= 4 {
            let afterDigits = rest.dropFirst(digits.count)
            if afterDigits.hasPrefix(". ") || afterDigits.hasPrefix(") ") {
                return (indent, "\(digits).", nil, String(afterDigits.dropFirst(2)))
            }
        }
        return nil
    }

    static func splitTableRow(_ row: String) -> [String] {
        var trimmed = row.trimmingCharacters(in: .whitespaces)
        if trimmed.hasPrefix("|") { trimmed.removeFirst() }
        if trimmed.hasSuffix("|") && !trimmed.hasSuffix("\\|") { trimmed.removeLast() }
        var cells: [String] = []
        var current = ""
        var escaped = false
        for ch in trimmed {
            if escaped {
                current.append(ch)
                escaped = false
            } else if ch == "\\" {
                escaped = true
            } else if ch == "|" {
                cells.append(current.trimmingCharacters(in: .whitespaces))
                current = ""
            } else {
                current.append(ch)
            }
        }
        if escaped { current.append("\\") }
        cells.append(current.trimmingCharacters(in: .whitespaces))
        return cells
    }

    static func isTableSeparator(_ row: String) -> Bool {
        let cleaned = row.replacingOccurrences(of: "[| :\\-]", with: "", options: .regularExpression)
        return cleaned.isEmpty && row.contains("-")
    }

    static func parseTableAlignments(_ row: String) -> [ColumnAlign] {
        splitTableRow(row).map { cell in
            let s = cell.trimmingCharacters(in: .whitespaces)
            let left = s.hasPrefix(":")
            let right = s.hasSuffix(":")
            if left && right { return .center }
            if right { return .trailing }
            return .leading
        }
    }

    var blocks: [Block] { Self.parseBlocks(text) }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            ForEach(blocks) { block in
                blockView(block)
            }
        }.textSelection(.enabled)
    }

    @ViewBuilder
    private func blockView(_ block: Block) -> some View {
        switch block.kind {
        case "heading":
            headingView(block.text)
        case "divider":
            Divider().padding(.vertical, 2)
        case "math":
            MathBlockView(latex: block.text)
        case "code":
            CodeBlockView(text: block.text, language: block.language)
        case "callout":
            calloutView(kind: block.meta, bodyText: block.text)
        case "quote":
            quoteView(block.text)
        case "list":
            listView(block.text)
        case "table":
            tableView(block.text)
        default:
            RichTextView(text: block.text, fontSize: 14)
                .lineSpacing(7)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func headingView(_ raw: String) -> some View {
        let hashes = raw.prefix(while: { $0 == "#" }).count
        let size: CGFloat = hashes >= 4 ? 15 : hashes == 3 ? 16.5 : hashes == 2 ? 18.5 : 22
        let title = String(raw.drop(while: { $0 == "#" || $0 == " " }))
        return RichTextView(text: title, fontSize: size, weight: .semibold)
            .padding(.top, hashes <= 2 ? 8 : 4)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func quoteView(_ raw: String) -> some View {
        HStack(alignment: .top, spacing: 12) {
            RoundedRectangle(cornerRadius: 1.5).fill(Color.secondary.opacity(0.45)).frame(width: 3)
            RichTextView(text: raw, fontSize: 13.5, baseColor: .secondary)
                .lineSpacing(6)
                .frame(maxWidth: .infinity, alignment: .leading)
        }.padding(.vertical, 2)
    }

    private func calloutView(kind: String, bodyText: String) -> some View {
        let spec: (title: String, symbol: String, color: Color) = {
            switch kind {
            case "TIP": return ("提示", "lightbulb.fill", Color(nsColor: .systemGreen))
            case "IMPORTANT": return ("重要", "exclamationmark.bubble.fill", Color(nsColor: .systemPurple))
            case "WARNING": return ("注意", "exclamationmark.triangle.fill", Color(nsColor: .systemOrange))
            case "CAUTION": return ("警告", "octagon.fill", Color(nsColor: .systemRed))
            default: return ("备注", "info.circle.fill", Color(nsColor: .systemBlue))
            }
        }()
        let shape = RoundedRectangle(cornerRadius: 10)
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Image(systemName: spec.symbol).font(.system(size: 12, weight: .semibold))
                Text(spec.title).font(.system(size: 12, weight: .semibold))
            }.foregroundStyle(spec.color)
            if !bodyText.isEmpty {
                RichTextView(text: bodyText, fontSize: 13.5)
                    .lineSpacing(6)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .padding(.leading, 16).padding(.trailing, 14).padding(.vertical, 11)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(spec.color.opacity(scheme == .dark ? 0.12 : 0.08), in: shape)
        .overlay(alignment: .leading) {
            Rectangle().fill(spec.color).frame(width: 3.5)
        }
        .clipShape(shape)
        .overlay { shape.strokeBorder(spec.color.opacity(0.24), lineWidth: 1) }
    }

    private func listView(_ raw: String) -> some View {
        let items: [ListItem] = raw.components(separatedBy: "\n").enumerated().compactMap { index, line in
            guard let parsed = Self.parseListLine(line) else { return nil }
            return ListItem(id: index, indent: min(parsed.indent, 4), marker: parsed.marker,
                            checked: parsed.checked, content: parsed.content)
        }
        return VStack(alignment: .leading, spacing: 7) {
            ForEach(items) { item in
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    if let checked = item.checked {
                        Image(systemName: checked ? "checkmark.square.fill" : "square")
                            .font(.system(size: 13))
                            .foregroundStyle(checked ? Color.accentColor : Color.secondary)
                            .frame(width: 16, alignment: .center)
                    } else {
                        Text(item.marker).font(.system(size: 13, weight: .medium)).foregroundStyle(.secondary)
                            .frame(minWidth: item.marker.count == 1 ? 10 : 18, alignment: .trailing)
                    }
                    RichTextView(text: item.content, fontSize: 14,
                                 baseColor: item.checked == true ? .secondary : .primary)
                        .lineSpacing(6)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }.padding(.leading, CGFloat(item.indent) * 16)
            }
        }
    }

    private func tableView(_ raw: String) -> some View {
        let rawLines = raw.components(separatedBy: "\n")
        let alignments = rawLines.first(where: Self.isTableSeparator).map(Self.parseTableAlignments) ?? []
        let parsedRows = rawLines
            .filter { !Self.isTableSeparator($0) }
            .map { Self.splitTableRow($0) }
        let rowCount = parsedRows.count
        let grid = Grid(alignment: .leading, horizontalSpacing: 22, verticalSpacing: 0) {
            ForEach(0..<rowCount, id: \.self) { rowIndex in
                tableGridRow(parsedRows[rowIndex], alignments: alignments, isHeader: rowIndex == 0)
                if rowIndex == 0 && rowCount > 1 {
                    Divider().gridCellUnsizedAxes(.horizontal)
                } else if rowIndex < rowCount - 1 {
                    Divider().opacity(0.45).gridCellUnsizedAxes(.horizontal)
                }
            }
        }.padding(.horizontal, 16).padding(.vertical, 8)
        return ViewThatFits(in: .horizontal) {
            grid.fixedSize(horizontal: true, vertical: false)
                .workspaceGlass(in: RoundedRectangle(cornerRadius: 10))
                .clipShape(RoundedRectangle(cornerRadius: 10))
            ScrollView(.horizontal) {
                grid
            }
            .workspaceGlass(in: RoundedRectangle(cornerRadius: 10))
            .clipShape(RoundedRectangle(cornerRadius: 10))
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func tableGridRow(_ cells: [String], alignments: [ColumnAlign], isHeader: Bool) -> some View {
        GridRow {
            ForEach(0..<cells.count, id: \.self) { colIndex in
                let align = colIndex < alignments.count ? alignments[colIndex] : .leading
                RichTextView(text: cells[colIndex], fontSize: 13,
                             weight: isHeader ? .semibold : .regular,
                             baseColor: isHeader ? .primary : .primary.opacity(0.92))
                    .multilineTextAlignment(align.textAlignment)
                    .frame(maxWidth: 320, alignment: align.frameAlignment)
                    .padding(.vertical, 8)
            }
        }
    }
}

/// Splits inline text into protected code spans, inline LaTeX math, and Markdown runs
/// BEFORE Markdown parsing so backslash-escaped \(...\) is never corrupted.
enum RichInlineSegment: Equatable {
    case markdown(String)
    case code(String)
    case math(String)
}

enum RichInlineTokenizer {
    static func tokenize(_ input: String) -> [RichInlineSegment] {
        var result: [RichInlineSegment] = []
        let chars = Array(input)
        let n = chars.count
        var i = 0
        var buffer = ""

        func flushMarkdown() {
            if !buffer.isEmpty {
                result.append(.markdown(buffer))
                buffer = ""
            }
        }

        while i < n {
            // 1. Inline code span (`...` or ``...``)
            if chars[i] == "`" {
                var ticks = 0
                while i + ticks < n && chars[i + ticks] == "`" { ticks += 1 }
                if let close = findMatchingTicks(chars, from: i + ticks, count: ticks) {
                    flushMarkdown()
                    var content = String(chars[(i + ticks)..<close])
                    if content.count >= 2 && content.first == " " && content.last == " " && content.contains(where: { $0 != " " }) {
                        content = String(content.dropFirst().dropLast())
                    }
                    result.append(.code(content))
                    i = close + ticks
                    continue
                }
            }

            // 2. Inline math \( ... \) or inline \[ ... \]
            if chars[i] == "\\", i + 1 < n, (chars[i + 1] == "(" || chars[i + 1] == "[") {
                let escapedBefore = i > 0 && chars[i - 1] == "\\"
                if !escapedBefore {
                    let closeChar: Character = chars[i + 1] == "(" ? ")" : "]"
                    if let close = findEscapedClose(chars, from: i + 2, char: closeChar) {
                        let inner = String(chars[(i + 2)..<close]).trimmingCharacters(in: .whitespaces)
                        if !inner.isEmpty {
                            flushMarkdown()
                            result.append(.math(inner))
                            i = close + 2
                            continue
                        }
                    }
                }
            }

            // 3. Inline $ ... $ math (strict Pandoc/KaTeX boundary rules so "$ 或 $$" and "$100" stay literal)
            if chars[i] == "$" {
                let escaped = i > 0 && chars[i - 1] == "\\"
                let isDouble = (i + 1 < n && chars[i + 1] == "$")
                if !escaped && !isDouble && i + 1 < n && !chars[i + 1].isWhitespace {
                    if let close = findInlineDollarClose(chars, from: i + 1) {
                        let inner = String(chars[(i + 1)..<close])
                        if !inner.isEmpty {
                            flushMarkdown()
                            result.append(.math(inner))
                            i = close + 1
                            continue
                        }
                    }
                }
                if isDouble {
                    buffer.append("$$")
                    i += 2
                    continue
                }
            }

            buffer.append(chars[i])
            i += 1
        }
        flushMarkdown()
        return result
    }

    private static func findMatchingTicks(_ chars: [Character], from start: Int, count: Int) -> Int? {
        let n = chars.count
        var j = start
        while j <= n - count {
            if chars[j] == "`" {
                var run = 0
                while j + run < n && chars[j + run] == "`" { run += 1 }
                if run == count { return j }
                j += run
            } else {
                j += 1
            }
        }
        return nil
    }

    private static func findEscapedClose(_ chars: [Character], from start: Int, char: Character) -> Int? {
        let n = chars.count
        var j = start
        while j + 1 < n {
            if chars[j] == "\\" && chars[j + 1] == char {
                return j
            }
            j += 1
        }
        return nil
    }

    private static func findInlineDollarClose(_ chars: [Character], from start: Int) -> Int? {
        let n = chars.count
        var j = start
        while j < n {
            if chars[j] == "\n" { return nil }
            if chars[j] == "`" { return nil }
            if chars[j] == "$" {
                let escaped = j > start && chars[j - 1] == "\\"
                let prevSpace = chars[j - 1].isWhitespace
                let nextDigit = (j + 1 < n && chars[j + 1].isNumber)
                let nextDollar = (j + 1 < n && chars[j + 1] == "$")
                if !escaped && !prevSpace && !nextDigit && !nextDollar {
                    return j
                }
            }
            j += 1
        }
        return nil
    }
}

/// Renders rich inline Markdown, styled inline code, clickable safe URLs, and inline LaTeX math.
/// Protects inline math with Private-Use-Area placeholders BEFORE Markdown parsing so bold/italic/link
/// spans wrapping inline code or math (e.g. `**目前不能读取任何 \`codespace\` 项目代码**`) parse intact,
/// and emits a SINGLE unified AttributedString whenever no 2D math image is present (avoiding SwiftUI
/// multi-Text concatenation layout glitches).
struct RichTextView: View {
    let text: String
    var fontSize: CGFloat = 14
    var weight: Font.Weight = .regular
    var baseColor: Color = .primary
    @Environment(\.colorScheme) private var scheme

    private enum RenderChunk {
        case attributed(AttributedString)
        case mathImage(NSImage)
    }

    var body: some View {
        let chunks = buildChunks()
        chunks.reduce(Text("")) { partial, chunk in
            switch chunk {
            case .attributed(let attr):
                return partial + Text(attr)
            case .mathImage(let image):
                let lift = -max(0, (image.size.height - fontSize) * 0.34)
                return partial + Text(Image(nsImage: image)).baselineOffset(lift)
            }
        }
        .font(.system(size: fontSize, weight: weight))
        .foregroundStyle(baseColor)
    }

    /// Replaces only inline math spans with PUA placeholders while leaving backtick code spans
    /// intact inside the Markdown string so `**bold \`code\` bold**` parses natively.
    static func extractInlineMath(_ input: String) -> (markdown: String, formulas: [String]) {
        let segments = RichInlineTokenizer.tokenize(input)
        var markdown = ""
        var formulas: [String] = []
        for seg in segments {
            switch seg {
            case .markdown(let s):
                markdown.append(s)
            case .code(let code):
                let ticks = code.contains("`") ? "``" : "`"
                let pad = (code.hasPrefix("`") || code.hasSuffix("`")) ? " " : ""
                markdown.append("\(ticks)\(pad)\(code)\(pad)\(ticks)")
            case .math(let latex):
                let idx = formulas.count
                formulas.append(latex)
                markdown.append("\u{E000}\(idx)\u{E001}")
            }
        }
        return (markdown, formulas)
    }

    private func buildChunks() -> [RenderChunk] {
        let (md, formulas) = Self.extractInlineMath(text)
        let styled = styledMarkdown(md)
        if formulas.isEmpty {
            return [.attributed(styled)]
        }
        var chunks: [RenderChunk] = []
        var current = AttributedString()

        func flushCurrent() {
            if !current.characters.isEmpty {
                chunks.append(.attributed(current))
                current = AttributedString()
            }
        }

        let fullString = String(styled.characters)
        var cursor = fullString.startIndex

        while let openIdx = fullString[cursor...].firstIndex(of: "\u{E000}"),
              let closeIdx = fullString[openIdx...].firstIndex(of: "\u{E001}") {
            if cursor < openIdx,
               let aStart = AttributedString.Index(cursor, within: styled),
               let aEnd = AttributedString.Index(openIdx, within: styled) {
                current.append(AttributedString(styled[aStart..<aEnd]))
            }
            let numStart = fullString.index(after: openIdx)
            let tokenNum = Int(fullString[numStart..<closeIdx])
            if let tokenNum, tokenNum >= 0, tokenNum < formulas.count {
                let latex = formulas[tokenNum]
                let node = TeXParser.parse(latex)
                if TeXParser.isFlatInline(node) {
                    current.append(FlatInlineMathFormatter.format(node, fontSize: fontSize + 1.2))
                } else if let img = InlineMathImageCache.image(for: latex, fontSize: fontSize + 0.5, dark: scheme == .dark) {
                    flushCurrent()
                    chunks.append(.mathImage(img))
                } else {
                    current.append(FlatInlineMathFormatter.format(node, fontSize: fontSize + 1.2))
                }
            }
            cursor = fullString.index(after: closeIdx)
        }
        if cursor < fullString.endIndex,
           let aStart = AttributedString.Index(cursor, within: styled) {
            current.append(AttributedString(styled[aStart..<styled.endIndex]))
        }
        flushCurrent()
        return chunks
    }

    private func styledMarkdown(_ raw: String) -> AttributedString {
        var attr = (try? AttributedString(markdown: raw, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace))) ?? AttributedString(raw)
        let codeBg = scheme == .dark ? Color.white.opacity(0.13) : Color.black.opacity(0.075)
        let codeFont = Font.system(size: max(11, fontSize - 1.2), design: .monospaced)
        for run in attr.runs {
            if let url = run.link {
                let allowed = ["http", "https"].contains(url.scheme?.lowercased() ?? "")
                if allowed {
                    attr[run.range].foregroundColor = Color.accentColor
                    attr[run.range].underlineStyle = .single
                } else {
                    attr[run.range].link = nil
                }
            }
            if run.inlinePresentationIntent?.contains(.code) == true {
                attr[run.range].font = codeFont
                attr[run.range].backgroundColor = codeBg
            }
        }
        // Auto-link bare https:// or http:// URLs when not already linked
        let plain = String(attr.characters)
        if plain.contains("http://") || plain.contains("https://"),
           let regex = Self.urlRegex {
            let ns = plain as NSString
            for match in regex.matches(in: plain, range: NSRange(location: 0, length: ns.length)) {
                var urlString = ns.substring(with: match.range)
                while let last = urlString.last, ".,;:!?)]}。，；！？）》】".contains(last) {
                    urlString.removeLast()
                }
                guard let url = URL(string: urlString),
                      let swiftRange = Range(NSRange(location: match.range.location, length: (urlString as NSString).length), in: plain),
                      let attrStart = AttributedString.Index(swiftRange.lowerBound, within: attr),
                      let attrEnd = AttributedString.Index(swiftRange.upperBound, within: attr) else { continue }
                let range = attrStart..<attrEnd
                if attr[range].link == nil {
                    attr[range].link = url
                    attr[range].foregroundColor = Color.accentColor
                    attr[range].underlineStyle = .single
                }
            }
        }
        return attr
    }

    private static let urlRegex = try? NSRegularExpression(pattern: #"https?://[^\s<>\"\'\u{3000}-\u{303F}\u{FF00}-\u{FFEF}]+"#)
}

/// Lightweight single-pass syntax highlighter for common engineering languages.
enum CodeSyntaxHighlighter {
    static func highlight(_ code: String, language: String, dark: Bool) -> AttributedString {
        var result = AttributedString(code)
        let lang = language.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let kwColor: Color = dark ? Color(red: 0.79, green: 0.56, blue: 0.98) : Color(red: 0.54, green: 0.17, blue: 0.67)
        let strColor: Color = dark ? Color(red: 0.96, green: 0.58, blue: 0.47) : Color(red: 0.72, green: 0.21, blue: 0.14)
        let numColor: Color = dark ? Color(red: 0.49, green: 0.78, blue: 0.96) : Color(red: 0.10, green: 0.42, blue: 0.72)
        let comColor: Color = dark ? Color(red: 0.52, green: 0.62, blue: 0.55) : Color(red: 0.36, green: 0.48, blue: 0.39)
        let typeColor: Color = dark ? Color(red: 0.45, green: 0.85, blue: 0.78) : Color(red: 0.08, green: 0.49, blue: 0.45)

        let keywords = keywordSet(for: lang)
        let hashComments = ["py", "python", "sh", "bash", "zsh", "shell", "yaml", "yml", "toml", "ruby", "rb", "r"].contains(lang)
        let dashComments = ["sql"].contains(lang)

        let chars = Array(code)
        let n = chars.count
        var i = 0

        func colorRange(_ start: Int, _ end: Int, color: Color) {
            guard start < end else { return }
            let sIdx = code.index(code.startIndex, offsetBy: start)
            let eIdx = code.index(code.startIndex, offsetBy: end)
            if let aStart = AttributedString.Index(sIdx, within: result),
               let aEnd = AttributedString.Index(eIdx, within: result) {
                result[aStart..<aEnd].foregroundColor = color
            }
        }

        while i < n {
            // Line comments // or # or --
            if !hashComments && !dashComments && chars[i] == "/" && i + 1 < n && chars[i + 1] == "/" {
                let start = i
                while i < n && chars[i] != "\n" { i += 1 }
                colorRange(start, i, color: comColor)
                continue
            }
            if !hashComments && chars[i] == "/" && i + 1 < n && chars[i + 1] == "*" {
                let start = i; i += 2
                while i + 1 < n && !(chars[i] == "*" && chars[i + 1] == "/") { i += 1 }
                i = min(n, i + 2)
                colorRange(start, i, color: comColor)
                continue
            }
            if hashComments && chars[i] == "#" {
                let start = i
                while i < n && chars[i] != "\n" { i += 1 }
                colorRange(start, i, color: comColor)
                continue
            }
            if dashComments && chars[i] == "-" && i + 1 < n && chars[i + 1] == "-" {
                let start = i
                while i < n && chars[i] != "\n" { i += 1 }
                colorRange(start, i, color: comColor)
                continue
            }

            // String literals
            if chars[i] == "\"" || chars[i] == "'" {
                let quote = chars[i]
                let start = i; i += 1
                while i < n && chars[i] != quote && chars[i] != "\n" {
                    if chars[i] == "\\" && i + 1 < n { i += 2 } else { i += 1 }
                }
                if i < n && chars[i] == quote { i += 1 }
                // JSON keys look cleaner in keyword/type tint when followed by ":"
                var k = i
                while k < n && chars[k] == " " { k += 1 }
                let isJsonKey = lang == "json" && k < n && chars[k] == ":"
                colorRange(start, i, color: isJsonKey ? typeColor : strColor)
                continue
            }

            // Numbers
            if chars[i].isNumber && (i == 0 || (!chars[i - 1].isLetter && chars[i - 1] != "_")) {
                let start = i
                while i < n && (chars[i].isNumber || chars[i] == "." || chars[i] == "_" || chars[i] == "x" || chars[i] == "X" || ("a"..."f").contains(chars[i]) || ("A"..."F").contains(chars[i])) {
                    i += 1
                }
                colorRange(start, i, color: numColor)
                continue
            }

            // Identifiers, keywords, types
            if chars[i].isLetter || chars[i] == "_" || chars[i] == "@" {
                let start = i
                i += 1
                while i < n && (chars[i].isLetter || chars[i].isNumber || chars[i] == "_") { i += 1 }
                let word = String(chars[start..<i])
                if word.hasPrefix("@") || keywords.contains(word) || (lang == "sql" && keywords.contains(word.uppercased())) {
                    colorRange(start, i, color: kwColor)
                } else if let first = word.first, first.isUppercase, word.count > 1, word.contains(where: \.isLowercase) {
                    colorRange(start, i, color: typeColor)
                }
                continue
            }

            i += 1
        }
        return result
    }

    private static func keywordSet(for lang: String) -> Set<String> {
        switch lang {
        case "swift":
            return ["import", "struct", "class", "enum", "protocol", "extension", "func", "let", "var", "if", "else", "guard", "switch", "case", "default", "for", "in", "while", "repeat", "return", "throw", "throws", "try", "catch", "do", "async", "await", "actor", "some", "any", "private", "fileprivate", "internal", "public", "static", "mutating", "final", "override", "init", "deinit", "self", "Self", "nil", "true", "false", "where", "typealias", "defer"]
        case "py", "python":
            return ["import", "from", "as", "def", "class", "return", "yield", "if", "elif", "else", "for", "in", "while", "break", "continue", "pass", "try", "except", "finally", "raise", "with", "lambda", "async", "await", "and", "or", "not", "is", "None", "True", "False", "self", "global", "nonlocal", "assert"]
        case "js", "javascript", "ts", "typescript", "jsx", "tsx":
            return ["import", "export", "from", "default", "function", "const", "let", "var", "class", "extends", "interface", "type", "enum", "if", "else", "switch", "case", "for", "of", "in", "while", "return", "throw", "try", "catch", "finally", "async", "await", "new", "this", "super", "null", "undefined", "true", "false", "typeof", "instanceof", "as", "readonly"]
        case "sh", "bash", "zsh", "shell":
            return ["if", "then", "else", "elif", "fi", "for", "in", "do", "done", "while", "case", "esac", "function", "local", "export", "set", "unset", "return", "exit", "true", "false", "echo", "cd", "trap", "exec"]
        case "sql":
            return ["SELECT", "FROM", "WHERE", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "ON", "GROUP", "BY", "ORDER", "HAVING", "LIMIT", "OFFSET", "INSERT", "INTO", "VALUES", "UPDATE", "SET", "DELETE", "CREATE", "TABLE", "INDEX", "ALTER", "DROP", "AS", "AND", "OR", "NOT", "IN", "IS", "NULL", "DISTINCT", "COUNT", "SUM", "AVG", "MIN", "MAX", "CASE", "WHEN", "THEN", "ELSE", "END", "UNION", "WITH"]
        case "go", "golang":
            return ["package", "import", "func", "type", "struct", "interface", "var", "const", "if", "else", "switch", "case", "default", "for", "range", "return", "defer", "go", "chan", "select", "map", "nil", "true", "false", "break", "continue"]
        case "rs", "rust":
            return ["use", "mod", "pub", "fn", "let", "mut", "const", "struct", "enum", "impl", "trait", "for", "in", "if", "else", "match", "while", "loop", "return", "async", "await", "move", "ref", "self", "Self", "true", "false", "where", "type", "unsafe"]
        case "json":
            return ["true", "false", "null"]
        default:
            return ["if", "else", "for", "while", "return", "function", "def", "class", "struct", "let", "var", "const", "import", "true", "false", "null", "nil", "None"]
        }
    }
}

private struct CodeBlockView: View {
    let text: String
    let language: String
    @Environment(\.colorScheme) private var scheme
    @State private var copied = false

    private var label: String {
        let key = language.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch key {
        case "": return "代码"
        case "sh", "bash", "zsh", "shell": return "Shell"
        case "py", "python": return "Python"
        case "js", "javascript": return "JavaScript"
        case "ts", "typescript": return "TypeScript"
        case "jsx": return "JSX"
        case "tsx": return "TSX"
        case "json": return "JSON"
        case "sql": return "SQL"
        case "yaml", "yml": return "YAML"
        case "html": return "HTML"
        case "css": return "CSS"
        case "md", "markdown": return "Markdown"
        case "rs", "rust": return "Rust"
        case "go", "golang": return "Go"
        case "cpp", "c++": return "C++"
        default: return language.prefix(1).uppercased() + language.dropFirst()
        }
    }

    private var lineCount: Int {
        max(1, text.components(separatedBy: "\n").count)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Text(label).font(.caption.weight(.medium)).foregroundStyle(.secondary)
                if lineCount > 1 {
                    Text("\(lineCount) 行").font(.caption2).foregroundStyle(.tertiary)
                }
                Spacer()
                Button {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(text, forType: .string)
                    copied = true
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: copied ? "checkmark" : "doc.on.doc")
                        Text(copied ? "已复制" : "复制")
                    }
                }.font(.caption).foregroundStyle(copied ? Color.accentColor : Color.secondary).buttonStyle(.plain)
            }
            Divider().opacity(0.45)
            ScrollView(.horizontal) {
                Text(CodeSyntaxHighlighter.highlight(text, language: language, dark: scheme == .dark))
                    .font(.system(size: 12.5, design: .monospaced))
                    .lineSpacing(4)
                    .fixedSize(horizontal: true, vertical: false)
                    .textSelection(.enabled)
            }
        }.padding(14).workspaceGlass(in: RoundedRectangle(cornerRadius: 10))
        .task(id: copied) {
            guard copied else { return }
            try? await Task.sleep(nanoseconds: 1_500_000_000)
            copied = false
        }
    }
}
