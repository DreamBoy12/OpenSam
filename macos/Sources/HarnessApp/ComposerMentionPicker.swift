import SwiftUI
import AppKit

struct ComposerMentionToken: Equatable {
    let triggerRange: NSRange
    let query: String
}

enum ComposerMention {
    private static let maxQueryUTF16Length = 40
    private static let stopCharacters = CharacterSet.whitespacesAndNewlines
        .union(CharacterSet(charactersIn: ":：,，。；;！？!?\"'“”‘’「」『』()（）[]【】<>《》/\\`"))
    private static let asciiEmailPrecedingCharacters = CharacterSet(
        charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._+-@/"
    )

    static func normalized(_ value: String) -> String {
        value.precomposedStringWithCompatibilityMapping
            .folding(options: [.caseInsensitive, .diacriticInsensitive, .widthInsensitive], locale: nil)
            .lowercased()
    }

    static func isSelectable(_ agent: DesktopAgentEntry, in settings: DesktopAgentSettings) -> Bool {
        agent.enabled && !agent.alias.isEmpty && settings.issues[agent.id] == nil
    }

    /// Detect an active `@query` / `＠query` token immediately preceding the caret.
    /// Ignores IME marked composition, email-like ASCII prefixes (`user@domain`), and backtick code spans.
    static func detect(in text: String, selectedRange: NSRange, hasMarkedText: Bool) -> ComposerMentionToken? {
        guard !hasMarkedText, selectedRange.length == 0 else { return nil }
        let ns = text as NSString
        let caret = selectedRange.location
        guard caret >= 1, caret <= ns.length else { return nil }

        let lowerBound = max(0, caret - maxQueryUTF16Length - 1)
        var index = caret
        var foundAt: Int?

        while index > lowerBound {
            let range = ns.rangeOfComposedCharacterSequence(at: index - 1)
            let piece = ns.substring(with: range)
            if piece == "@" || piece == "＠" {
                foundAt = range.location
                break
            }
            if piece.unicodeScalars.contains(where: { stopCharacters.contains($0) }) {
                return nil
            }
            index = range.location
        }

        guard let atLocation = foundAt else { return nil }

        if atLocation > 0 {
            let prevRange = ns.rangeOfComposedCharacterSequence(at: atLocation - 1)
            let prevPiece = ns.substring(with: prevRange)
            if prevPiece.unicodeScalars.allSatisfy({ asciiEmailPrecedingCharacters.contains($0) }) {
                return nil
            }
        }

        if isInsideCodeSpan(ns, before: atLocation) {
            return nil
        }

        let triggerCharacterLength = ns.rangeOfComposedCharacterSequence(at: atLocation).length
        let queryStart = atLocation + triggerCharacterLength
        let query = ns.substring(with: NSRange(location: queryStart, length: caret - queryStart))
        return ComposerMentionToken(
            triggerRange: NSRange(location: atLocation, length: caret - atLocation),
            query: query
        )
    }

    private static func isInsideCodeSpan(_ ns: NSString, before location: Int) -> Bool {
        let prefix = ns.substring(to: location)
        let fenceCount = prefix.components(separatedBy: "```").count - 1
        if fenceCount % 2 == 1 { return true }
        let currentLine = prefix.components(separatedBy: .newlines).last ?? ""
        let inlineBackticks = currentLine.filter { $0 == "`" }.count
        return inlineBackticks % 2 == 1
    }

    static func candidates(from settings: DesktopAgentSettings, query: String) -> [DesktopAgentEntry] {
        let enabled = settings.agents.filter(\.enabled)
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return enabled }
        let q = normalized(trimmed)
        var scored: [(rank: Int, order: Int, agent: DesktopAgentEntry)] = []
        for (order, agent) in enabled.enumerated() {
            let alias = normalized(agent.alias)
            let name = normalized(agent.name)
            let rank: Int?
            if alias.hasPrefix(q) { rank = 0 }
            else if name.hasPrefix(q) { rank = 1 }
            else if alias.contains(q) { rank = 2 }
            else if name.contains(q) { rank = 3 }
            else { rank = nil }
            if let rank {
                scored.append((rank, order, agent))
            }
        }
        return scored.sorted { ($0.rank, $0.order) < ($1.rank, $1.order) }.map(\.agent)
    }

    /// Identify the Agent currently targeted by a leading `@alias` / `/agent alias` prefix, if any.
    static func activeLeadingAgent(in text: String, settings: DesktopAgentSettings) -> DesktopAgentEntry? {
        guard let match = leadingMentionMatch(in: text, settings: settings) else { return nil }
        let key = normalized(match.matchedName)
        return settings.agents.first { normalized($0.alias) == key || normalized($0.name) == key }
    }

    /// Replace any active `@query` trigger and normalize the message so `@<alias> ` appears once at the start.
    static func apply(agent: DesktopAgentEntry, to text: String, token: ComposerMentionToken?,
                      settings: DesktopAgentSettings) -> (text: String, caretUTF16: Int) {
        let ns = text as NSString
        let remainder: String
        let caretInRemainder: Int

        if let token,
           token.triggerRange.location >= 0,
           token.triggerRange.location + token.triggerRange.length <= ns.length {
            var before = ns.substring(to: token.triggerRange.location)
            var after = ns.substring(from: token.triggerRange.location + token.triggerRange.length)

            if before.isEmpty {
                after = stripLeadingInlineSeparator(after)
            } else if after.isEmpty || after.first?.isNewline == true {
                before = stripTrailingHorizontalSpaces(before)
            } else if endsWithHorizontalSpace(before) && startsWithHorizontalSpace(after) {
                after = String(after.drop(while: { $0 == " " || $0 == "\t" }))
                if !before.hasSuffix(" ") && !before.hasSuffix("\t") {
                    before += " "
                }
            }

            remainder = before + after
            caretInRemainder = (before as NSString).length
        } else {
            remainder = text
            caretInRemainder = ns.length
        }

        let prompt: String
        let promptCaret: Int
        if let existing = leadingMentionMatch(in: remainder, settings: settings) {
            prompt = (remainder as NSString).substring(from: existing.prefixUTF16Length)
            promptCaret = max(0, caretInRemainder - existing.prefixUTF16Length)
        } else {
            prompt = remainder
            promptCaret = caretInRemainder
        }

        let prefix = "@\(agent.alias) "
        let finalText = prefix + prompt
        let finalCaret = (prefix as NSString).length + promptCaret
        return (finalText, finalCaret)
    }

    /// Remove a leading `@alias` / `/agent alias` prefix when clearing an explicit mention.
    static func clearingLeadingMention(in text: String, settings: DesktopAgentSettings) -> (text: String, caretUTF16: Int) {
        guard let existing = leadingMentionMatch(in: text, settings: settings) else {
            return (text, (text as NSString).length)
        }
        let prompt = (text as NSString).substring(from: existing.prefixUTF16Length)
        return (prompt, (prompt as NSString).length)
    }

    private struct LeadingMatch {
        let matchedName: String
        let prefixUTF16Length: Int
    }

    private static func leadingMentionMatch(in text: String, settings: DesktopAgentSettings) -> LeadingMatch? {
        let names = Array(Set(settings.agents.flatMap { [$0.name, $0.alias] }.filter { !$0.isEmpty }))
            .sorted { $0.count > $1.count }
        guard !names.isEmpty else { return nil }
        let alternation = names.map(NSRegularExpression.escapedPattern(for:)).joined(separator: "|")
        let pattern = "^[ \\t]*(?:/agent\\s+|[@＠])(\(alternation))(?=$|[\\s:：,，])[ \\t]*[:：,，]?[ \\t]*"
        guard let regex = try? NSRegularExpression(pattern: pattern, options: [.caseInsensitive]) else { return nil }
        let ns = text as NSString
        guard let match = regex.firstMatch(in: text, options: [], range: NSRange(location: 0, length: ns.length)),
              match.range.location == 0, match.numberOfRanges > 1 else { return nil }
        return LeadingMatch(
            matchedName: ns.substring(with: match.range(at: 1)),
            prefixUTF16Length: match.range.length
        )
    }

    private static func stripTrailingHorizontalSpaces(_ value: String) -> String {
        var copy = value
        while let last = copy.last, last == " " || last == "\t" {
            copy.removeLast()
        }
        return copy
    }

    private static func stripLeadingInlineSeparator(_ value: String) -> String {
        var copy = value
        while let first = copy.first, first == " " || first == "\t" {
            copy.removeFirst()
        }
        if let first = copy.first, [":", "：", ",", "，"].contains(first) {
            copy.removeFirst()
            while let next = copy.first, next == " " || next == "\t" {
                copy.removeFirst()
            }
        }
        return copy
    }

    private static func endsWithHorizontalSpace(_ value: String) -> Bool {
        guard let last = value.last else { return false }
        return last == " " || last == "\t"
    }

    private static func startsWithHorizontalSpace(_ value: String) -> Bool {
        guard let first = value.first else { return false }
        return first == " " || first == "\t"
    }
}

struct ComposerMentionPopup: View {
    let settings: DesktopAgentSettings
    let candidates: [DesktopAgentEntry]
    let query: String
    let activeAgentID: String?
    @Binding var highlightedID: String?
    @Binding var isHovered: Bool
    let onSelect: (DesktopAgentEntry) -> Void

    @Environment(\.colorScheme) private var scheme
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 14)
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Image(systemName: "at")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.secondary)
                Text("选择点名 Agent")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.secondary)
                Spacer(minLength: 8)
                Text("↑↓ 选择 · ⏎ 确认 · Esc 关闭")
                    .font(.system(size: 10))
                    .foregroundStyle(.tertiary)
            }
            .padding(.horizontal, 10)
            .padding(.top, 8)
            .padding(.bottom, 2)

            if candidates.isEmpty {
                HStack(spacing: 8) {
                    Image(systemName: "magnifyingglass")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                    Text("没有匹配「@\(query)」的可点名 Agent")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
                .frame(maxWidth: .infinity, alignment: .leading)
            } else {
                let list = VStack(alignment: .leading, spacing: 3) {
                    ForEach(candidates) { agent in
                        candidateRow(agent)
                    }
                }
                .padding(.horizontal, 6)
                .padding(.bottom, 6)

                if candidates.count > 6 {
                    ScrollView { list }
                        .frame(maxHeight: 264)
                } else {
                    list
                }
            }
        }
        .frame(width: 356)
        .background {
            if reduceTransparency {
                shape.fill(Palette.paper)
            } else {
                ZStack {
                    shape.fill(.regularMaterial)
                    shape.fill(Palette.paper.opacity(scheme == .dark ? 0.68 : 0.78))
                }
            }
        }
        .workspaceGlass(in: shape)
        .clipShape(shape)
        .shadow(color: .black.opacity(scheme == .dark ? 0.40 : 0.14), radius: 16, y: 6)
        .onHover { isHovered = $0 }
        .onDisappear { isHovered = false }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("可点名 Agent 列表")
        .accessibilityIdentifier("composer-mention-popup")
    }

    private var effectiveHighlightedID: String? {
        let selectable = candidates.filter { ComposerMention.isSelectable($0, in: settings) }
        if let highlightedID, selectable.contains(where: { $0.id == highlightedID }) {
            return highlightedID
        }
        return selectable.first?.id
    }

    private func candidateRow(_ agent: DesktopAgentEntry) -> some View {
        let issue = settings.issues[agent.id]
        let selectable = ComposerMention.isSelectable(agent, in: settings)
        let selected = selectable && effectiveHighlightedID == agent.id
        let isDefault = agent.id == settings.default_id
        let isCurrent = agent.id == activeAgentID
        let rowShape = RoundedRectangle(cornerRadius: 9)

        return Button {
            guard selectable else { return }
            onSelect(agent)
        } label: {
            HStack(spacing: 10) {
                Image(systemName: agent.kind == "codex" ? "terminal" : "network")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(selectable ? .primary : .secondary)
                    .frame(width: 26, height: 26)
                    .background(Color.primary.opacity(scheme == .dark ? 0.10 : 0.06), in: RoundedRectangle(cornerRadius: 7))

                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Text(agent.name.isEmpty ? agent.alias : agent.name)
                            .font(.system(size: 13, weight: .medium))
                            .foregroundStyle(selectable ? .primary : .secondary)
                            .lineLimit(1)
                        if !agent.alias.isEmpty {
                            Text("@\(agent.alias)")
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                    }
                    if let issue {
                        Text(issue)
                            .font(.system(size: 10))
                            .foregroundStyle(.orange)
                            .lineLimit(1)
                    }
                }

                Spacer(minLength: 6)

                if isCurrent {
                    Image(systemName: "checkmark")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(Color.accentColor)
                        .accessibilityLabel("当前已点名")
                }
                if isDefault {
                    Text("默认")
                        .font(.system(size: 10, weight: .medium))
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .workspaceGlass(in: Capsule())
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 7)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background {
                if selected {
                    ConversationCardBackground(kind: .selection)
                }
            }
            .contentShape(rowShape)
        }
        .buttonStyle(.plain)
        .disabled(!selectable)
        .onHover { hovering in
            if hovering && selectable {
                highlightedID = agent.id
            }
        }
        .accessibilityIdentifier("mention-candidate-\(agent.alias)")
    }
}
