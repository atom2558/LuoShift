import Foundation

enum AppLanguage: String, CaseIterable, Identifiable {
  case system, simplified = "zh-Hans", traditional = "zh-Hant", english = "en", japanese = "ja"
  var id: String { rawValue }
  var endonym: String {
    switch self {
    case .system: return L("跟随系统")
    case .simplified: return "简体中文"
    case .traditional: return "繁體中文"
    case .english: return "English"
    case .japanese: return "日本語"
    }
  }

  static func matching(_ preferred: [String]) -> AppLanguage {
    for identifier in preferred {
      let parts = identifier.lowercased().split(whereSeparator: { $0 == "-" || $0 == "_" })
      switch parts.first {
      case "zh":
        if parts.contains("hans") { return .simplified }
        return !Set(parts).isDisjoint(with: ["tw", "hk", "mo", "hant"]) ? .traditional : .simplified
      case "en": return .english
      case "ja": return .japanese
      default: continue
      }
    }
    return .english
  }

  var resolved: AppLanguage {
    self == .system ? Self.matching(Locale.preferredLanguages) : self
  }
}

// Keep app preferences out of profiles and session backups. The standalone utility
// shares the explicit choice with the app. Tests use an isolated defaults suite.
final class LanguageStore {
  static let shared = LanguageStore()
  private let lock = NSLock()
  private let preferences: UserDefaults
  private let key = "LuoshuDisplayLanguage"
  private var current: AppLanguage
  private var translations: [String: String]

  private static func catalog(_ language: AppLanguage) -> [String: String] {
    guard let folder = Bundle.main.resourceURL,
          let data = try? Data(contentsOf: folder.appendingPathComponent(language.rawValue + ".lproj/Localizable.strings")),
          let text = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: String]
    else { return [:] }
    return text
  }

  init() {
    let identifier = "local.cofl.network-scenes"
    if Bundle.main.bundleIdentifier == identifier + ".recovery-tool" {
      preferences = UserDefaults(suiteName: identifier) ?? .standard
    } else {
      preferences = .standard
    }
    let selection = ProcessInfo.processInfo.environment["LUOSHU_LANGUAGE"] ?? preferences.string(forKey: key) ?? "system"
    current = AppLanguage(rawValue: selection) ?? .system
    translations = Self.catalog(current.resolved)
  }

  var choice: AppLanguage {
    lock.lock()
    defer { lock.unlock() }
    return current
  }

  func select(_ choice: AppLanguage, persist: Bool = true) {
    let table = Self.catalog(choice.resolved)
    lock.lock()
    current = choice
    translations = table
    lock.unlock()
    if persist { preferences.set(choice.rawValue, forKey: key) }
    NotificationCenter.default.post(name: .luoshuLanguageChanged, object: nil)
  }

  func translation(_ key: String) -> String {
    lock.lock()
    defer { lock.unlock() }
    return translations[key] ?? key
  }
}

extension Notification.Name {
  static let luoshuLanguageChanged = Notification.Name("LuoshuLanguageChanged")
}

// Substitute from the original template once, so braces and percent signs in
// user-provided scene names, addresses or network services stay literal.
func L(_ key: String, _ arguments: CustomStringConvertible...) -> String {
  let template = LanguageStore.shared.translation(key)
  guard !arguments.isEmpty else { return template }
  var text = ""
  var cursor = template.startIndex
  while let start = template[cursor...].firstIndex(of: "{"),
        let end = template[start...].firstIndex(of: "}") {
    text.append(contentsOf: template[cursor..<start])
    if let index = Int(template[template.index(after: start)..<end]), arguments.indices.contains(index) {
      text.append(arguments[index].description)
    } else {
      text.append(contentsOf: template[start...end])
    }
    cursor = template.index(after: end)
  }
  text.append(contentsOf: template[cursor...])
  return text
}

#if !LUOSHU_HELPER
import SwiftUI

struct LanguagePicker: View {
  @State private var choice = LanguageStore.shared.choice
  var body: some View {
    Menu {
      ForEach(AppLanguage.allCases) { item in
        Button {
          guard choice != item else { return }
          choice = item
          LanguageStore.shared.select(item)
        } label: {
          if item == choice { Label(item.endonym, systemImage: "checkmark") }
          else { Text(item.endonym) }
        }
      }
    } label: {
      Label(choice.resolved.endonym, systemImage: "globe")
    }
    .menuStyle(.borderlessButton).fixedSize().id(choice)
    .onReceive(NotificationCenter.default.publisher(for: .luoshuLanguageChanged)) { _ in
      choice = LanguageStore.shared.choice
    }
    .accessibilityLabel(L("语言") + " · " + choice.resolved.endonym)
    .help(L("语言"))
  }
}
#endif
