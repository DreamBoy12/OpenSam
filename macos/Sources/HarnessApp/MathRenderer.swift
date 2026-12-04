import SwiftUI
import AppKit

/// Pure-native offline LaTeX math parser & renderer using macOS built-in STIX math fonts.
/// Never executes HTML, JS, or external network resources.

indirect enum TeXNode: Equatable {
    case sequence([TeXNode])
    case variable(String)
    case number(String)
    case operatorSymbol(String, spaced: Bool)
    case text(String, style: MathTextStyle)
    case greek(String, italic: Bool)
    case script(base: TeXNode, sup: TeXNode?, sub: TeXNode?)
    case bigOp(symbol: String, isIntegral: Bool, sub: TeXNode?, sup: TeXNode?)
    case fraction(num: TeXNode, den: TeXNode, bar: Bool)
    case sqrt(index: TeXNode?, body: TeXNode)
    case accent(kind: MathAccent, body: TeXNode)
    case delimited(left: String, body: TeXNode, right: String)
    case matrix(left: String, right: String, rows: [[TeXNode]], alignLeading: Bool)
    case space(CGFloat)
}

enum MathTextStyle: Equatable {
    case normal, roman, bold, italic, blackboard, calligraphic, monospace
}

enum MathAccent: Equatable {
    case hat, bar, overline, vec, tilde, dot, ddot, underline
}

enum TeXParser {
    private enum Token: Equatable {
        case command(String)
        case lbrace, rbrace, lbracket, rbracket
        case caret, underscore, amp, newline
        case text(Character)
    }

    static func parse(_ source: String) -> TeXNode {
        let tokens = tokenize(source)
        var index = 0
        return parseSequence(tokens, index: &index, stopAt: { _ in false })
    }

    /// True if the formula can render natively inside an AttributedString without losing 2D layout.
    static func isFlatInline(_ node: TeXNode) -> Bool {
        switch node {
        case .sequence(let items):
            return items.allSatisfy(isFlatInline)
        case .variable, .number, .operatorSymbol, .text, .greek, .space:
            return true
        case .script(let base, let sup, let sub):
            // Keep both sup+sub simultaneous scripts (like x_i^2) or nested scripts in 2D mode for crisp stacking.
            if sup != nil && sub != nil { return false }
            let scriptNode = sup ?? sub
            return isFlatAtom(base) && (scriptNode.map(isFlatScriptContent) ?? true)
        case .bigOp, .fraction, .sqrt, .accent, .delimited, .matrix:
            return false
        }
    }

    private static func isFlatAtom(_ node: TeXNode) -> Bool {
        switch node {
        case .variable, .number, .greek, .text: return true
        case .sequence(let items): return items.allSatisfy(isFlatAtom)
        default: return false
        }
    }

    private static func isFlatScriptContent(_ node: TeXNode) -> Bool {
        switch node {
        case .variable, .number, .greek, .text, .operatorSymbol, .space: return true
        case .sequence(let items): return items.allSatisfy(isFlatScriptContent)
        default: return false
        }
    }

    private static func tokenize(_ input: String) -> [Token] {
        var result: [Token] = []
        let chars = Array(input)
        var i = 0
        while i < chars.count {
            let c = chars[i]
            if c == "%" {
                while i < chars.count && chars[i] != "\n" { i += 1 }
                continue
            }
            if c == "\\" {
                i += 1
                guard i < chars.count else { break }
                let next = chars[i]
                if next == "\\" {
                    result.append(.newline); i += 1; continue
                }
                if next.isLetter {
                    var name = ""
                    while i < chars.count && chars[i].isLetter {
                        name.append(chars[i]); i += 1
                    }
                    result.append(.command(name))
                } else {
                    result.append(.command(String(next)))
                    i += 1
                }
                continue
            }
            switch c {
            case "{": result.append(.lbrace)
            case "}": result.append(.rbrace)
            case "[": result.append(.lbracket)
            case "]": result.append(.rbracket)
            case "^": result.append(.caret)
            case "_": result.append(.underscore)
            case "&": result.append(.amp)
            case " ", "\t", "\n", "\r": break
            default: result.append(.text(c))
            }
            i += 1
        }
        return result
    }

    private static func parseSequence(_ tokens: [Token], index: inout Int, stopAt: (Token) -> Bool) -> TeXNode {
        var nodes: [TeXNode] = []
        while index < tokens.count {
            let tok = tokens[index]
            if stopAt(tok) { break }
            if case .rbrace = tok { break }
            if case .command(let cmd) = tok, cmd == "right" || cmd == "end" { break }
            let atom = parseAtomWithScripts(tokens, index: &index)
            nodes.append(atom)
        }
        if nodes.count == 1 { return nodes[0] }
        return .sequence(nodes)
    }

    private static func parseAtomWithScripts(_ tokens: [Token], index: inout Int) -> TeXNode {
        var base = parseAtom(tokens, index: &index)
        var sup: TeXNode?
        var sub: TeXNode?
        while index < tokens.count {
            if tokens[index] == .caret {
                index += 1
                let arg = parseGroupOrAtom(tokens, index: &index)
                sup = sup == nil ? arg : .sequence([sup!, arg])
            } else if tokens[index] == .underscore {
                index += 1
                let arg = parseGroupOrAtom(tokens, index: &index)
                sub = sub == nil ? arg : .sequence([sub!, arg])
            } else {
                break
            }
        }
        if sup != nil || sub != nil {
            if case let .bigOp(symbol, isIntegral, existingSub, existingSup) = base {
                return .bigOp(symbol: symbol, isIntegral: isIntegral, sub: sub ?? existingSub, sup: sup ?? existingSup)
            }
            base = .script(base: base, sup: sup, sub: sub)
        }
        return base
    }

    private static func parseGroupOrAtom(_ tokens: [Token], index: inout Int) -> TeXNode {
        guard index < tokens.count else { return .sequence([]) }
        if tokens[index] == .lbrace {
            index += 1
            let content = parseSequence(tokens, index: &index, stopAt: { $0 == .rbrace })
            if index < tokens.count && tokens[index] == .rbrace { index += 1 }
            return content
        }
        return parseAtom(tokens, index: &index)
    }

    private static func parseBracketArg(_ tokens: [Token], index: inout Int) -> TeXNode? {
        guard index < tokens.count, tokens[index] == .lbracket else { return nil }
        index += 1
        let content = parseSequence(tokens, index: &index, stopAt: { $0 == .rbracket })
        if index < tokens.count && tokens[index] == .rbracket { index += 1 }
        return content
    }

    private static func parseRawGroup(_ tokens: [Token], index: inout Int) -> String {
        guard index < tokens.count else { return "" }
        if tokens[index] == .lbrace {
            index += 1
            var out = ""
            var depth = 1
            while index < tokens.count && depth > 0 {
                switch tokens[index] {
                case .lbrace: depth += 1; out.append("{")
                case .rbrace: depth -= 1; if depth > 0 { out.append("}") }
                case .text(let c): out.append(c)
                case .command(let cmd):
                    if cmd == " " { out.append(" ") }
                    else if let sym = symbolTable[cmd] { out.append(sym.0) }
                    else { out.append(cmd) }
                case .lbracket: out.append("[")
                case .rbracket: out.append("]")
                case .caret: out.append("^")
                case .underscore: out.append("_")
                case .amp: out.append("&")
                case .newline: out.append(" ")
                }
                index += 1
            }
            return out
        }
        if case .text(let c) = tokens[index] { index += 1; return String(c) }
        return ""
    }

    private static func parseDelimiter(_ tokens: [Token], index: inout Int) -> String {
        guard index < tokens.count else { return "" }
        let tok = tokens[index]
        index += 1
        switch tok {
        case .text("."): return ""
        case .text(let c): return String(c)
        case .lbracket: return "["
        case .rbracket: return "]"
        case .command("{"): return "{"
        case .command("}"): return "}"
        case .command("|"), .command("Vert"): return "‖"
        case .command("vert"): return "|"
        case .command("langle"): return "⟨"
        case .command("rangle"): return "⟩"
        case .command("lfloor"): return "⌊"
        case .command("rfloor"): return "⌋"
        case .command("lceil"): return "⌈"
        case .command("rceil"): return "⌉"
        default: return ""
        }
    }

    private static func parseAtom(_ tokens: [Token], index: inout Int) -> TeXNode {
        guard index < tokens.count else { return .sequence([]) }
        let tok = tokens[index]
        switch tok {
        case .lbrace:
            return parseGroupOrAtom(tokens, index: &index)
        case .rbrace, .amp, .newline:
            index += 1; return .sequence([])
        case .lbracket:
            index += 1; return .operatorSymbol("[", spaced: false)
        case .rbracket:
            index += 1; return .operatorSymbol("]", spaced: false)
        case .caret, .underscore:
            return .sequence([])
        case .text(let c):
            index += 1
            if c.isNumber {
                var num = String(c)
                while index < tokens.count, case .text(let d) = tokens[index], d.isNumber || d == "." {
                    num.append(d); index += 1
                }
                return .number(num)
            }
            if c.isLetter && c.isASCII {
                return .variable(String(c))
            }
            if c == "-" { return .operatorSymbol("−", spaced: true) }
            if ["=", "+", "<", ">"].contains(c) { return .operatorSymbol(String(c), spaced: true) }
            if [",", ";", ":"].contains(c) { return .operatorSymbol(String(c), spaced: false) }
            if c == "'" { return .operatorSymbol("′", spaced: false) }
            if c == "*" { return .operatorSymbol("∗", spaced: true) }
            return .text(String(c), style: .normal)
        case .command(let cmd):
            index += 1
            return parseCommand(cmd, tokens: tokens, index: &index)
        }
    }

    private static func parseCommand(_ cmd: String, tokens: [Token], index: inout Int) -> TeXNode {
        switch cmd {
        case "frac", "dfrac", "tfrac":
            let num = parseGroupOrAtom(tokens, index: &index)
            let den = parseGroupOrAtom(tokens, index: &index)
            return .fraction(num: num, den: den, bar: true)
        case "binom", "dbinom", "tbinom":
            let num = parseGroupOrAtom(tokens, index: &index)
            let den = parseGroupOrAtom(tokens, index: &index)
            return .delimited(left: "(", body: .fraction(num: num, den: den, bar: false), right: ")")
        case "sqrt":
            let rootIdx = parseBracketArg(tokens, index: &index)
            let body = parseGroupOrAtom(tokens, index: &index)
            return .sqrt(index: rootIdx, body: body)
        case "left":
            let left = parseDelimiter(tokens, index: &index)
            let body = parseSequence(tokens, index: &index, stopAt: {
                if case .command("right") = $0 { return true }
                return false
            })
            var right = ""
            if index < tokens.count, case .command("right") = tokens[index] {
                index += 1
                right = parseDelimiter(tokens, index: &index)
            }
            return .delimited(left: left, body: body, right: right)
        case "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr", "biggl", "biggr":
            return .operatorSymbol(parseDelimiter(tokens, index: &index), spaced: false)
        case "begin":
            let env = parseRawGroup(tokens, index: &index)
            return parseEnvironment(env, tokens: tokens, index: &index)
        case "text", "textrm", "mbox":
            return .text(parseRawGroup(tokens, index: &index), style: .normal)
        case "mathrm", "operatorname":
            return .text(parseRawGroup(tokens, index: &index), style: .roman)
        case "mathbf", "boldsymbol", "bm":
            return .text(parseRawGroup(tokens, index: &index), style: .bold)
        case "mathit":
            return .text(parseRawGroup(tokens, index: &index), style: .italic)
        case "mathbb":
            return .text(blackboardMap(parseRawGroup(tokens, index: &index)), style: .blackboard)
        case "mathcal":
            return .text(calligraphicMap(parseRawGroup(tokens, index: &index)), style: .calligraphic)
        case "texttt", "mathsf":
            return .text(parseRawGroup(tokens, index: &index), style: .monospace)
        case "hat", "widehat":
            return .accent(kind: .hat, body: parseGroupOrAtom(tokens, index: &index))
        case "bar":
            return .accent(kind: .bar, body: parseGroupOrAtom(tokens, index: &index))
        case "overline":
            return .accent(kind: .overline, body: parseGroupOrAtom(tokens, index: &index))
        case "underline":
            return .accent(kind: .underline, body: parseGroupOrAtom(tokens, index: &index))
        case "vec", "overrightarrow":
            return .accent(kind: .vec, body: parseGroupOrAtom(tokens, index: &index))
        case "tilde", "widetilde":
            return .accent(kind: .tilde, body: parseGroupOrAtom(tokens, index: &index))
        case "dot":
            return .accent(kind: .dot, body: parseGroupOrAtom(tokens, index: &index))
        case "ddot":
            return .accent(kind: .ddot, body: parseGroupOrAtom(tokens, index: &index))
        case ",", ";", ":", " ":
            return .space(3)
        case "quad":
            return .space(10)
        case "qquad":
            return .space(18)
        case "!":
            return .space(-1)
        case "limits", "nolimits", "displaystyle", "textstyle", "scriptstyle", "nonumber", "tag":
            if cmd == "tag" { _ = parseRawGroup(tokens, index: &index) }
            return .sequence([])
        case "not":
            if index < tokens.count, case .command("in") = tokens[index] {
                index += 1; return .operatorSymbol("∉", spaced: true)
            }
            if index < tokens.count, case .text("=") = tokens[index] {
                index += 1; return .operatorSymbol("≠", spaced: true)
            }
            return .operatorSymbol("¬", spaced: false)
        default:
            if let op = bigOperators[cmd] {
                return .bigOp(symbol: op.0, isIntegral: op.1, sub: nil, sup: nil)
            }
            if let greek = greekLetters[cmd] {
                return .greek(greek.0, italic: greek.1)
            }
            if let sym = symbolTable[cmd] {
                return .operatorSymbol(sym.0, spaced: sym.1)
            }
            if romanFunctions.contains(cmd) {
                return .text(cmd, style: .roman)
            }
            if ["{", "}", "%", "$", "&", "#", "_"].contains(cmd) {
                return .operatorSymbol(cmd, spaced: false)
            }
            return .text(cmd, style: .roman)
        }
    }

    private static func parseEnvironment(_ env: String, tokens: [Token], index: inout Int) -> TeXNode {
        if env == "array" { _ = parseRawGroup(tokens, index: &index) }
        var rows: [[TeXNode]] = []
        var currentRow: [TeXNode] = []
        while index < tokens.count {
            if case .command("end") = tokens[index] {
                index += 1
                _ = parseRawGroup(tokens, index: &index)
                break
            }
            let cell = parseSequence(tokens, index: &index, stopAt: { tok in
                if tok == .amp || tok == .newline { return true }
                if case .command("end") = tok { return true }
                return false
            })
            currentRow.append(cell)
            if index < tokens.count {
                if tokens[index] == .amp {
                    index += 1
                } else if tokens[index] == .newline {
                    index += 1
                    rows.append(currentRow)
                    currentRow = []
                }
            }
        }
        if !currentRow.isEmpty { rows.append(currentRow) }
        let (left, right, alignLeading): (String, String, Bool) = {
            switch env {
            case "pmatrix": return ("(", ")", false)
            case "bmatrix": return ("[", "]", false)
            case "Bmatrix": return ("{", "}", false)
            case "vmatrix": return ("|", "|", false)
            case "Vmatrix": return ("‖", "‖", false)
            case "cases", "dcases": return ("{", "", true)
            default: return ("", "", true)
            }
        }()
        return .matrix(left: left, right: right, rows: rows, alignLeading: alignLeading)
    }

    private static let bigOperators: [String: (String, Bool)] = [
        "sum": ("∑", false), "prod": ("∏", false), "coprod": ("∐", false),
        "int": ("∫", true), "iint": ("∬", true), "iiint": ("∭", true), "oint": ("∮", true),
        "bigcup": ("⋃", false), "bigcap": ("⋂", false), "bigoplus": ("⨁", false), "bigotimes": ("⨂", false),
        "lim": ("lim", false), "limsup": ("lim sup", false), "liminf": ("lim inf", false),
        "max": ("max", false), "min": ("min", false), "sup": ("sup", false), "inf": ("inf", false),
        "argmax": ("arg max", false), "argmin": ("arg min", false),
    ]

    private static let romanFunctions: Set<String> = [
        "sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan",
        "sinh", "cosh", "tanh", "log", "ln", "lg", "exp", "det", "dim", "ker",
        "deg", "gcd", "hom", "Pr", "arg", "mod", "bmod", "pmod", "softmax", "sigmoid"
    ]

    private static let greekLetters: [String: (String, Bool)] = [
        "alpha": ("α", true), "beta": ("β", true), "gamma": ("γ", true), "delta": ("δ", true),
        "epsilon": ("ϵ", true), "varepsilon": ("ε", true), "zeta": ("ζ", true), "eta": ("η", true),
        "theta": ("θ", true), "vartheta": ("ϑ", true), "iota": ("ι", true), "kappa": ("κ", true),
        "lambda": ("λ", true), "mu": ("μ", true), "nu": ("ν", true), "xi": ("ξ", true),
        "pi": ("π", true), "varpi": ("ϖ", true), "rho": ("ρ", true), "varrho": ("ϱ", true),
        "sigma": ("σ", true), "varsigma": ("ς", true), "tau": ("τ", true), "upsilon": ("υ", true),
        "phi": ("ϕ", true), "varphi": ("φ", true), "chi": ("χ", true), "psi": ("ψ", true), "omega": ("ω", true),
        "Gamma": ("Γ", false), "Delta": ("Δ", false), "Theta": ("Θ", false), "Lambda": ("Λ", false),
        "Xi": ("Ξ", false), "Pi": ("Π", false), "Sigma": ("Σ", false), "Upsilon": ("Υ", false),
        "Phi": ("Φ", false), "Psi": ("Ψ", false), "Omega": ("Ω", false),
    ]

    private static let symbolTable: [String: (String, Bool)] = [
        "times": ("×", true), "cdot": ("·", true), "cdots": ("⋯", true), "ldots": ("…", false), "dots": ("…", false),
        "vdots": ("⋮", false), "ddots": ("⋱", false), "div": ("÷", true), "pm": ("±", true), "mp": ("∓", true),
        "le": ("≤", true), "leq": ("≤", true), "ge": ("≥", true), "geq": ("≥", true), "ne": ("≠", true), "neq": ("≠", true),
        "approx": ("≈", true), "equiv": ("≡", true), "sim": ("∼", true), "simeq": ("≃", true), "cong": ("≅", true),
        "propto": ("∝", true), "ll": ("≪", true), "gg": ("≫", true),
        "in": ("∈", true), "notin": ("∉", true), "ni": ("∋", true), "subset": ("⊂", true), "subseteq": ("⊆", true),
        "supset": ("⊃", true), "supseteq": ("⊇", true), "cup": ("∪", true), "cap": ("∩", true), "setminus": ("∖", true),
        "emptyset": ("∅", false), "varnothing": ("∅", false),
        "forall": ("∀", false), "exists": ("∃", false), "nexists": ("∄", false), "neg": ("¬", false), "lnot": ("¬", false),
        "land": ("∧", true), "wedge": ("∧", true), "lor": ("∨", true), "vee": ("∨", true),
        "to": ("→", true), "rightarrow": ("→", true), "leftarrow": ("←", true), "gets": ("←", true),
        "leftrightarrow": ("↔", true), "Rightarrow": ("⇒", true), "Leftarrow": ("⇐", true),
        "Leftrightarrow": ("⇔", true), "iff": ("⇔", true), "implies": ("⇒", true), "mapsto": ("↦", true),
        "longrightarrow": ("⟶", true), "longleftarrow": ("⟵", true), "uparrow": ("↑", false), "downarrow": ("↓", false),
        "infty": ("∞", false), "partial": ("∂", false), "nabla": ("∇", false), "ell": ("ℓ", false), "hbar": ("ℏ", false),
        "Re": ("ℜ", false), "Im": ("ℑ", false), "aleph": ("ℵ", false), "deg": ("°", false), "angle": ("∠", false),
        "perp": ("⊥", true), "parallel": ("∥", true), "mid": ("∣", true), "circ": ("∘", true), "bullet": ("•", true),
        "oplus": ("⊕", true), "otimes": ("⊗", true), "odot": ("⊙", true), "star": ("⋆", true), "ast": ("∗", true),
        "langle": ("⟨", false), "rangle": ("⟩", false), "lfloor": ("⌊", false), "rfloor": ("⌋", false),
        "lceil": ("⌈", false), "rceil": ("⌉", false), "vert": ("|", false), "Vert": ("‖", false), "|": ("‖", false),
        "therefore": ("∴", true), "because": ("∵", true), "triangle": ("△", false), "square": ("□", false),
    ]

    private static func blackboardMap(_ input: String) -> String {
        let map: [Character: String] = [
            "C": "ℂ", "E": "𝔼", "F": "𝔽", "H": "ℍ", "N": "ℕ", "P": "ℙ", "Q": "ℚ", "R": "ℝ", "Z": "ℤ", "1": "𝟙"
        ]
        return input.map { map[$0] ?? String($0) }.joined()
    }

    private static func calligraphicMap(_ input: String) -> String {
        let map: [Character: String] = [
            "A": "𝒜", "B": "ℬ", "C": "𝒞", "D": "𝒟", "E": "ℰ", "F": "ℱ", "G": "𝒢", "H": "ℋ", "I": "ℐ",
            "J": "𝒥", "K": "𝒦", "L": "ℒ", "M": "ℳ", "N": "𝒩", "O": "𝒪", "P": "𝒫", "Q": "𝒬", "R": "ℛ",
            "S": "𝒮", "T": "𝒯", "U": "𝒰", "V": "𝒱", "W": "𝒲", "X": "𝒳", "Y": "𝒴", "Z": "𝒵"
        ]
        return input.map { map[$0] ?? String($0) }.joined()
    }
}

enum MathFonts {
    static func serif(size: CGFloat, italic: Bool = false, bold: Bool = false) -> Font {
        let name: String
        if bold && italic { name = "STIXGeneral-BoldItalic" }
        else if bold { name = "STIXGeneral-Bold" }
        else if italic { name = "STIXGeneral-Italic" }
        else { name = "STIXGeneral" }
        if NSFont(name: name, size: size) != nil { return .custom(name, size: size) }
        var font = Font.system(size: size, weight: bold ? .semibold : .regular, design: .serif)
        if italic { font = font.italic() }
        return font
    }

    static func nsSerif(size: CGFloat, italic: Bool = false, bold: Bool = false) -> NSFont {
        let name: String
        if bold && italic { name = "STIXGeneral-BoldItalic" }
        else if bold { name = "STIXGeneral-Bold" }
        else if italic { name = "STIXGeneral-Italic" }
        else { name = "STIXGeneral" }
        if let font = NSFont(name: name, size: size) { return font }
        let base = NSFont.systemFont(ofSize: size, weight: bold ? .semibold : .regular)
        if italic { return NSFontManager.shared.convert(base, toHaveTrait: .italicFontMask) }
        return base
    }
}

/// Renders flat inline TeX nodes directly into AttributedString for crisp native text selection & wrapping.
enum FlatInlineMathFormatter {
    static func format(_ node: TeXNode, fontSize: CGFloat = 15) -> AttributedString {
        var result = AttributedString()
        append(node, to: &result, fontSize: fontSize, baselineOffset: 0)
        return result
    }

    private static func append(_ node: TeXNode, to out: inout AttributedString, fontSize: CGFloat, baselineOffset: CGFloat) {
        switch node {
        case .sequence(let items):
            for item in items { append(item, to: &out, fontSize: fontSize, baselineOffset: baselineOffset) }
        case .variable(let s):
            out.append(styled(s, font: MathFonts.nsSerif(size: fontSize, italic: true), baseline: baselineOffset))
        case .number(let s):
            out.append(styled(s, font: MathFonts.nsSerif(size: fontSize), baseline: baselineOffset))
        case .greek(let s, let italic):
            out.append(styled(s, font: MathFonts.nsSerif(size: fontSize, italic: italic), baseline: baselineOffset))
        case .operatorSymbol(let s, let spaced):
            let text = spaced ? " \(s) " : s
            out.append(styled(text, font: MathFonts.nsSerif(size: fontSize), baseline: baselineOffset))
        case .text(let s, let style):
            let font: NSFont = {
                switch style {
                case .bold: return MathFonts.nsSerif(size: fontSize, bold: true)
                case .italic: return MathFonts.nsSerif(size: fontSize, italic: true)
                case .monospace: return NSFont.monospacedSystemFont(ofSize: fontSize * 0.9, weight: .regular)
                case .normal: return NSFont.systemFont(ofSize: fontSize * 0.93)
                default: return MathFonts.nsSerif(size: fontSize)
                }
            }()
            out.append(styled(s, font: font, baseline: baselineOffset))
        case .space(let pt):
            out.append(styled(pt >= 8 ? "  " : " ", font: MathFonts.nsSerif(size: fontSize), baseline: baselineOffset))
        case .script(let base, let sup, let sub):
            append(base, to: &out, fontSize: fontSize, baselineOffset: baselineOffset)
            let scriptSize = max(9.5, fontSize * 0.72)
            if let sup {
                append(sup, to: &out, fontSize: scriptSize, baselineOffset: baselineOffset + fontSize * 0.32)
            }
            if let sub {
                append(sub, to: &out, fontSize: scriptSize, baselineOffset: baselineOffset - fontSize * 0.18)
            }
        default:
            break
        }
    }

    private static func styled(_ string: String, font: NSFont, baseline: CGFloat) -> AttributedString {
        var attr = AttributedString(string)
        attr.font = Font(font)
        if baseline != 0 { attr.baselineOffset = baseline }
        return attr
    }
}

/// Full 2D native SwiftUI TeX renderer for display equations and complex inline expressions.
struct MathExprView: View {
    let node: TeXNode
    var fontSize: CGFloat = 17
    var displayMode: Bool = true
    var color: Color = .primary

    var body: some View {
        render(node, size: fontSize)
            .foregroundStyle(color)
            .fixedSize()
    }

    private func render(_ node: TeXNode, size: CGFloat) -> AnyView {
        switch node {
        case .sequence(let items):
            return AnyView(
                HStack(alignment: .center, spacing: 0.5) {
                    ForEach(0..<items.count, id: \.self) { i in
                        render(items[i], size: size)
                    }
                }
            )
        case .variable(let s):
            return AnyView(Text(s).font(MathFonts.serif(size: size, italic: true)))
        case .number(let s):
            return AnyView(Text(s).font(MathFonts.serif(size: size)))
        case .greek(let s, let italic):
            return AnyView(Text(s).font(MathFonts.serif(size: size, italic: italic)))
        case .operatorSymbol(let s, let spaced):
            return AnyView(
                Text(s).font(MathFonts.serif(size: size))
                    .padding(.horizontal, spaced ? size * 0.18 : 0.5)
            )
        case .text(let s, let style):
            let font: Font = {
                switch style {
                case .bold: return MathFonts.serif(size: size, bold: true)
                case .italic: return MathFonts.serif(size: size, italic: true)
                case .monospace: return .system(size: size * 0.86, design: .monospaced)
                case .normal: return .system(size: size * 0.88)
                default: return MathFonts.serif(size: size)
                }
            }()
            return AnyView(Text(s).font(font))
        case .space(let pt):
            return AnyView(Color.clear.frame(width: max(0, pt), height: 1))
        case .script(let base, let sup, let sub):
            let scriptSize = max(9.5, size * 0.68)
            return AnyView(
                HStack(alignment: .center, spacing: 0.5) {
                    render(base, size: size)
                    if let sup, let sub {
                        VStack(alignment: .leading, spacing: max(0, size * 0.08)) {
                            render(sup, size: scriptSize)
                            render(sub, size: scriptSize)
                        }
                    } else if let sup {
                        render(sup, size: scriptSize).offset(y: -size * 0.28)
                    } else if let sub {
                        render(sub, size: scriptSize).offset(y: size * 0.22)
                    }
                }
            )
        case .bigOp(let symbol, let isIntegral, let sub, let sup):
            let opSize = displayMode ? size * (isIntegral ? 1.55 : 1.45) : size * 1.18
            let limitSize = max(9, size * 0.62)
            let isWordOp = symbol.count > 1 && symbol.first?.isASCII == true
            let symbolView = Text(symbol).font(MathFonts.serif(size: isWordOp ? size : opSize))
            if isIntegral || !displayMode {
                return AnyView(
                    HStack(alignment: .center, spacing: 1) {
                        symbolView
                        if sup != nil || sub != nil {
                            VStack(alignment: .leading, spacing: displayMode ? size * 0.18 : 0) {
                                if let sup { render(sup, size: limitSize) } else { Color.clear.frame(width: 1, height: limitSize * 0.5) }
                                if let sub { render(sub, size: limitSize) } else { Color.clear.frame(width: 1, height: limitSize * 0.5) }
                            }
                        }
                    }.padding(.horizontal, 2)
                )
            } else {
                return AnyView(
                    VStack(spacing: 0) {
                        if let sup { render(sup, size: limitSize) }
                        symbolView.padding(.vertical, -2)
                        if let sub { render(sub, size: limitSize) }
                    }.padding(.horizontal, 3)
                )
            }
        case .fraction(let num, let den, let bar):
            let childSize = max(10, size * (displayMode ? 0.88 : 0.76))
            return AnyView(
                VStack(spacing: bar ? 2 : 3) {
                    render(num, size: childSize).padding(.horizontal, 3)
                    if bar {
                        Rectangle().fill(color.opacity(0.85)).frame(height: max(0.8, size * 0.055))
                    }
                    render(den, size: childSize).padding(.horizontal, 3)
                }.fixedSize(horizontal: true, vertical: true).padding(.horizontal, 2)
            )
        case .sqrt(let rootIdx, let body):
            let idxSize = max(8.5, size * 0.56)
            return AnyView(
                HStack(alignment: .center, spacing: 0) {
                    if let rootIdx {
                        render(rootIdx, size: idxSize).offset(x: 4, y: -size * 0.25)
                    }
                    RadicalShape()
                        .stroke(color, style: StrokeStyle(lineWidth: max(1.0, size * 0.065), lineCap: .round, lineJoin: .round))
                        .frame(width: size * 0.58)
                    render(body, size: size)
                        .padding(.top, 3)
                        .padding(.horizontal, 3)
                        .overlay(alignment: .top) {
                            Rectangle().fill(color).frame(height: max(0.9, size * 0.06))
                        }
                }.fixedSize(horizontal: true, vertical: true)
            )
        case .accent(let kind, let body):
            return AnyView(accentView(kind: kind, body: body, size: size))
        case .delimited(let left, let body, let right):
            return AnyView(
                HStack(alignment: .center, spacing: 2) {
                    if !left.isEmpty { StretchyDelimiter(glyph: left, color: color, fontSize: size) }
                    render(body, size: size)
                    if !right.isEmpty { StretchyDelimiter(glyph: right, color: color, fontSize: size) }
                }.fixedSize(horizontal: true, vertical: true)
            )
        case .matrix(let left, let right, let rows, let alignLeading):
            let cellSize = max(11, size * 0.9)
            return AnyView(
                HStack(alignment: .center, spacing: 3) {
                    if !left.isEmpty { StretchyDelimiter(glyph: left, color: color, fontSize: size) }
                    VStack(alignment: alignLeading ? .leading : .center, spacing: 5) {
                        ForEach(0..<rows.count, id: \.self) { r in
                            HStack(alignment: .center, spacing: 14) {
                                ForEach(0..<rows[r].count, id: \.self) { c in
                                    render(rows[r][c], size: cellSize)
                                }
                            }
                        }
                    }.padding(.horizontal, 4).padding(.vertical, 2)
                    if !right.isEmpty { StretchyDelimiter(glyph: right, color: color, fontSize: size) }
                }.fixedSize(horizontal: true, vertical: true)
            )
        }
    }

    @ViewBuilder
    private func accentView(kind: MathAccent, body: TeXNode, size: CGFloat) -> some View {
        switch kind {
        case .bar, .overline:
            VStack(spacing: 1.5) {
                Rectangle().fill(color).frame(height: max(0.9, size * 0.06))
                render(body, size: size)
            }.fixedSize(horizontal: true, vertical: true)
        case .underline:
            VStack(spacing: 1.5) {
                render(body, size: size)
                Rectangle().fill(color).frame(height: max(0.9, size * 0.06))
            }.fixedSize(horizontal: true, vertical: true)
        case .hat:
            VStack(spacing: -size * 0.35) {
                Text("ˆ").font(MathFonts.serif(size: size * 0.9))
                render(body, size: size)
            }
        case .tilde:
            VStack(spacing: -size * 0.38) {
                Text("˜").font(MathFonts.serif(size: size * 0.9))
                render(body, size: size)
            }
        case .vec:
            VStack(spacing: -size * 0.25) {
                Text("→").font(MathFonts.serif(size: size * 0.65))
                render(body, size: size)
            }
        case .dot:
            VStack(spacing: -size * 0.35) {
                Text("˙").font(MathFonts.serif(size: size * 0.9))
                render(body, size: size)
            }
        case .ddot:
            VStack(spacing: -size * 0.35) {
                Text("¨").font(MathFonts.serif(size: size * 0.9))
                render(body, size: size)
            }
        }
    }

}

/// Draws crisp height-adapting mathematical delimiters `(`, `)`, `[`, `]`, `{`, `}`, `|`, `‖`.
private struct StretchyDelimiter: View {
    let glyph: String
    let color: Color
    let fontSize: CGFloat

    var body: some View {
        switch glyph {
        case "(", ")", "[", "]", "{", "}", "|", "‖":
            let width: CGFloat = glyph == "|" ? 4 : glyph == "‖" ? 7 : max(7, fontSize * 0.42)
            DelimiterShape(glyph: glyph)
                .stroke(color, style: StrokeStyle(lineWidth: max(1.1, fontSize * 0.068), lineCap: .round, lineJoin: .round))
                .frame(width: width)
                .frame(minHeight: fontSize * 1.15, maxHeight: .infinity)
                .padding(.vertical, 1)
        default:
            Text(glyph).font(MathFonts.serif(size: fontSize * 1.15))
        }
    }
}

private struct DelimiterShape: Shape {
    let glyph: String
    func path(in rect: CGRect) -> Path {
        var p = Path()
        let x0 = rect.minX + 1, x1 = rect.maxX - 1
        let xm = rect.midX
        let y0 = rect.minY + 1, y1 = rect.maxY - 1
        let ym = rect.midY
        switch glyph {
        case "(":
            p.move(to: CGPoint(x: x1, y: y0))
            p.addQuadCurve(to: CGPoint(x: x1, y: y1), control: CGPoint(x: x0 - rect.width * 0.25, y: ym))
        case ")":
            p.move(to: CGPoint(x: x0, y: y0))
            p.addQuadCurve(to: CGPoint(x: x0, y: y1), control: CGPoint(x: x1 + rect.width * 0.25, y: ym))
        case "[":
            p.move(to: CGPoint(x: x1, y: y0))
            p.addLine(to: CGPoint(x: x0 + 1, y: y0))
            p.addLine(to: CGPoint(x: x0 + 1, y: y1))
            p.addLine(to: CGPoint(x: x1, y: y1))
        case "]":
            p.move(to: CGPoint(x: x0, y: y0))
            p.addLine(to: CGPoint(x: x1 - 1, y: y0))
            p.addLine(to: CGPoint(x: x1 - 1, y: y1))
            p.addLine(to: CGPoint(x: x0, y: y1))
        case "{":
            p.move(to: CGPoint(x: x1, y: y0))
            p.addCurve(to: CGPoint(x: x0, y: ym),
                       control1: CGPoint(x: xm - 1, y: y0),
                       control2: CGPoint(x: xm + 1, y: ym))
            p.addCurve(to: CGPoint(x: x1, y: y1),
                       control1: CGPoint(x: xm + 1, y: ym),
                       control2: CGPoint(x: xm - 1, y: y1))
        case "}":
            p.move(to: CGPoint(x: x0, y: y0))
            p.addCurve(to: CGPoint(x: x1, y: ym),
                       control1: CGPoint(x: xm + 1, y: y0),
                       control2: CGPoint(x: xm - 1, y: ym))
            p.addCurve(to: CGPoint(x: x0, y: y1),
                       control1: CGPoint(x: xm - 1, y: ym),
                       control2: CGPoint(x: xm + 1, y: y1))
        case "|":
            p.move(to: CGPoint(x: xm, y: y0)); p.addLine(to: CGPoint(x: xm, y: y1))
        case "‖":
            p.move(to: CGPoint(x: xm - 1.5, y: y0)); p.addLine(to: CGPoint(x: xm - 1.5, y: y1))
            p.move(to: CGPoint(x: xm + 1.5, y: y0)); p.addLine(to: CGPoint(x: xm + 1.5, y: y1))
        default: break
        }
        return p
    }
}

private struct RadicalShape: Shape {
    func path(in rect: CGRect) -> Path {
        var p = Path()
        p.move(to: CGPoint(x: rect.minX + 1, y: rect.midY + rect.height * 0.06))
        p.addLine(to: CGPoint(x: rect.minX + rect.width * 0.32, y: rect.midY))
        p.addLine(to: CGPoint(x: rect.minX + rect.width * 0.56, y: rect.maxY - 1))
        p.addLine(to: CGPoint(x: rect.maxX, y: rect.minY + 0.5))
        return p
    }
}

/// Caches 2x Retina rendered NSImages for complex inline formulas so scrolling stays O(1).
@MainActor
enum InlineMathImageCache {
    private static let cache: NSCache<NSString, NSImage> = {
        let c = NSCache<NSString, NSImage>()
        c.countLimit = 256
        return c
    }()

    static func image(for latex: String, fontSize: CGFloat, dark: Bool) -> NSImage? {
        let key = "\(dark ? "D" : "L"):\(Int(fontSize * 10)):\(latex)" as NSString
        if let cached = cache.object(forKey: key) { return cached }
        let node = TeXParser.parse(latex)
        let color: Color = dark ? Color(white: 0.93) : Color(white: 0.10)
        let view = MathExprView(node: node, fontSize: fontSize, displayMode: false, color: color)
            .padding(.horizontal, 1)
            .padding(.vertical, 1)
        let renderer = ImageRenderer(content: view)
        renderer.scale = 2.0
        guard let nsImage = renderer.nsImage else { return nil }
        cache.setObject(nsImage, forKey: key)
        return nsImage
    }
}

/// Standalone display formula card with horizontal scroll and Copy LaTeX button.
struct MathBlockView: View {
    let latex: String
    @State private var copied = false

    var body: some View {
        let node = TeXParser.parse(latex)
        VStack(alignment: .trailing, spacing: 4) {
            HStack {
                Spacer()
                Button {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(latex, forType: .string)
                    copied = true
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: copied ? "checkmark" : "doc.on.doc")
                        Text(copied ? "已复制 LaTeX" : "复制 LaTeX")
                    }
                }
                .font(.caption2)
                .foregroundStyle(copied ? Color.accentColor : Color.secondary)
                .buttonStyle(.plain)
            }
            ViewThatFits(in: .horizontal) {
                MathExprView(node: node, fontSize: 18, displayMode: true, color: .primary)
                    .padding(.vertical, 6)
                    .padding(.horizontal, 10)
                    .frame(maxWidth: .infinity, alignment: .center)
                ScrollView(.horizontal, showsIndicators: false) {
                    MathExprView(node: node, fontSize: 18, displayMode: true, color: .primary)
                        .padding(.vertical, 6)
                        .padding(.horizontal, 10)
                }
            }
        }
        .padding(.horizontal, 14).padding(.vertical, 10)
        .frame(maxWidth: .infinity)
        .workspaceGlass(in: RoundedRectangle(cornerRadius: 10))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("数学公式：\(latex)")
        .task(id: copied) {
            guard copied else { return }
            try? await Task.sleep(nanoseconds: 1_500_000_000)
            copied = false
        }
    }
}
