import SwiftUI

struct VoiceStageView: View {
    @ObservedObject var voice: VoiceModel
    let light: Bool
    let arabic: Bool
    let paused: Bool

    var body: some View {
        VStack(spacing: 0) {
            Spacer(minLength: 16)
            ParticleHeadView(phase: voice.phase, level: voice.level, paused: paused)
                .frame(maxWidth: 340)
                .frame(height: 370)
                .accessibilityLabel(arabic ? "شعار تشارم المتحرك" : "Animated Charm logo")
            Text(status)
                .font(.system(size: 11, weight: .semibold))
                .tracking(arabic ? 0 : 2.6)
                .foregroundStyle(.secondary)
                .padding(.top, 12)
            Text((voice.active ? voice.transcript.last?.text : nil) ?? detail)
                .font(.system(size: 15))
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .lineLimit(3)
                .frame(minHeight: 45)
                .padding(.horizontal, 30)
                .padding(.top, 9)
            Text(arabic ? "صوت مولّد بالذكاء الاصطناعي" : "AI-generated voice")
                .font(.caption2)
                .foregroundStyle(.tertiary)
                .padding(.top, 12)
                .accessibilityIdentifier("voice-ai-generated-disclosure")
            Spacer(minLength: 20)
            if let error = voice.error {
                Text(error)
                    .font(.footnote)
                    .foregroundStyle(.red)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 22)
                    .padding(.bottom, 12)
            }
        }
    }

    private func label(_ english: String, _ arabicText: String) -> String {
        arabic ? arabicText : english
    }

    private var status: String {
        switch voice.phase {
        case .ready: label("READY", "جاهز")
        case .connecting: label("CONNECTING", "جارٍ الاتصال")
        case .listening: voice.muted
            ? label("MICROPHONE MUTED", "الميكروفون مكتوم")
            : label("LISTENING", "أستمع")
        case .thinking: label("THINKING", "أفكر")
        case .speaking: label("SPEAKING", "أتحدث")
        case .error: label("READY", "جاهز")
        }
    }

    private var detail: String {
        switch voice.phase {
        case .ready: label(
            "Start voice when you’re ready.",
            "ابدأ التحدث عندما تكون جاهزًا."
        )
        case .connecting: label("Opening a private conversation…", "جارٍ فتح محادثة خاصة…")
        case .listening: label(
            "I’m listening.",
            "أنا أستمع."
        )
        case .thinking: label("Considering your request.", "أفكر في طلبك.")
        case .speaking: label("Charm is answering.", "تشارم يجيبك الآن.")
        case .error: label("Please try again.", "يرجى المحاولة مرة أخرى.")
        }
    }
}
