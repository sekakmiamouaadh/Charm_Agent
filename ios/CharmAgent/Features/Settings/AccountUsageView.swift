import SwiftUI

func usageNumber(_ value: Any?) -> Double {
    (value as? NSNumber)?.doubleValue ?? 0
}

func usageMinutes(_ seconds: Double) -> String {
    String(format: "%.1f min", seconds / 60)
}

func usageDate(_ raw: String?) -> String {
    guard let raw else { return "—" }
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    let date = formatter.date(from: raw) ?? ISO8601DateFormatter().date(from: raw)
    guard let date else { return raw }
    return date.formatted(date: .abbreviated, time: .shortened)
}

struct VoiceSessionItem: Identifiable {
    let id: String
    let startedAt: String
    let durationSeconds: Double
    let status: String

    init?(_ data: [String: Any]) {
        guard let id = data["id"] as? String,
              let startedAt = data["started_at"] as? String else { return nil }
        self.id = id
        self.startedAt = startedAt
        durationSeconds = usageNumber(data["duration_seconds"])
        status = data["status"] as? String ?? "closed"
    }

    func statusTitle(arabic: Bool) -> String {
        switch status {
        case "pending": arabic ? "جارٍ الاتصال" : "Connecting"
        case "active": arabic ? "نشطة" : "Active"
        case "unconfirmed": arabic ? "غير مؤكدة" : "Unconfirmed"
        default: arabic ? "مكتملة" : "Finished"
        }
    }
}

struct SubscriptionView: View {
    let arabic: Bool

    var body: some View {
        List {
            Section(arabic ? "حسابك" : "Your account") {
                LabeledContent(arabic ? "الوصول" : "Access",
                               value: arabic ? "تجريبي" : "Preview")
                Text(arabic
                     ? "لا توجد خطة مدفوعة أو مشتريات داخل التطبيق متاحة حاليًا. تظهر حدود الاستخدام الفعلية في صفحة الاستخدام."
                     : "There is no paid plan or in-app purchase available yet. Your actual allowances are shown in Usage.")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
        }
        .navigationTitle(arabic ? "الاشتراك" : "Subscription")
    }
}

struct AccountUsageView: View {
    let api: CharmAPI
    let arabic: Bool
    @State private var voice: [String: Any] = [:]
    @State private var history: [String: Any] = [:]
    @State private var chat: [String: Any] = [:]
    @State private var error: String?

    var body: some View {
        List {
            if let error {
                Section { Text(error).foregroundStyle(.red) }
            }
            Section(arabic ? "GPT-Live" : "GPT-Live") {
                let allowance = voice["allowance"] as? [String: Any] ?? [:]
                if allowance["unlimited"] as? Bool == true {
                    LabeledContent(arabic ? "الرصيد اليومي" : "Daily allowance",
                                   value: arabic ? "غير محدود" : "Unlimited")
                } else {
                    LabeledContent(arabic ? "المستخدم اليوم" : "Used today",
                                   value: usageMinutes(usageNumber(allowance["used_seconds"])))
                    LabeledContent(arabic ? "المتبقي اليوم" : "Remaining today",
                                   value: usageMinutes(usageNumber(allowance["remaining_seconds"])))
                    LabeledContent(arabic ? "الحد اليومي" : "Daily limit",
                                   value: usageMinutes(usageNumber(allowance["daily_limit_seconds"])))
                }
                LabeledContent(arabic ? "آخر ٧ أيام" : "Last 7 days",
                               value: usageMinutes(usageNumber(history["last_7_days_seconds"])))
                LabeledContent(arabic ? "هذا الشهر" : "This month",
                               value: usageMinutes(usageNumber(history["month_seconds"])))
                LabeledContent(arabic ? "التجديد" : "Daily reset",
                               value: usageDate(allowance["reset_at"] as? String))
            }
            Section(arabic ? "محادثات DeepSeek" : "DeepSeek chat") {
                let balance = chat["token_balance"] as? [String: Any] ?? [:]
                LabeledContent(arabic ? "الرموز المستخدمة" : "Tokens used",
                               value: "\(Int(usageNumber(balance["used_tokens"])))")
                if balance["unlimited"] as? Bool == true {
                    LabeledContent(arabic ? "الرصيد الشهري" : "Monthly allowance",
                                   value: arabic ? "غير محدود" : "Unlimited")
                } else {
                    LabeledContent(arabic ? "الرموز المتبقية" : "Tokens remaining",
                                   value: "\(Int(usageNumber(balance["remaining_tokens"])))")
                    LabeledContent(arabic ? "الحد الشهري" : "Monthly limit",
                                   value: "\(Int(usageNumber(balance["cap_tokens"])))")
                }
                LabeledContent(arabic ? "التجديد" : "Monthly reset",
                               value: (balance["resets_at"] as? String) ?? "—")
            }
            Section {
                Text(arabic
                     ? "تُحسب مدة الجلسات الصوتية من سجلات الخادم."
                     : "Voice session minutes come from server usage records.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        }
        .navigationTitle(arabic ? "الاستخدام" : "Usage")
        .task { await reload() }
        .refreshable { await reload() }
    }

    private func reload() async {
        do {
            async let voiceValue = api.voiceUsage(arabic: arabic)
            async let historyValue = api.voiceHistory(arabic: arabic)
            async let chatValue = api.chatUsage(arabic: arabic)
            voice = try await voiceValue
            history = try await historyValue
            chat = try await chatValue
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }
}

struct VoiceHistoryView: View {
    let api: CharmAPI
    let arabic: Bool
    @State private var sessions: [VoiceSessionItem] = []
    @State private var error: String?

    var body: some View {
        List {
            if let error { Text(error).foregroundStyle(.red) }
            if sessions.isEmpty && error == nil {
                ContentUnavailableView(arabic ? "لا توجد جلسات بعد" : "No voice sessions yet",
                                       systemImage: "waveform")
            }
            ForEach(sessions) { item in
                HStack {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(usageDate(item.startedAt))
                            .font(.body)
                        Text(item.statusTitle(arabic: arabic))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Text(usageMinutes(item.durationSeconds))
                        .monospacedDigit()
                }
            }
        }
        .navigationTitle(arabic ? "GPT-Live sessions" : "GPT-Live sessions")
        .task { await reload() }
        .refreshable { await reload() }
    }

    private func reload() async {
        do {
            let result = try await api.voiceHistory(arabic: arabic)
            sessions = (result["sessions"] as? [[String: Any]] ?? [])
                .compactMap(VoiceSessionItem.init)
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }
}
