import SwiftUI

private struct LogoPoint {
    let x: Double
    let y: Double
    let phaseSin: Double
    let phaseCos: Double
    let xSin: Double
    let xCos: Double
    let ySin: Double
    let yCos: Double
}

private struct LogoGroup {
    let color: Color
    let lightColor: Color
    let points: [LogoPoint]
}

private struct LogoGeometry {
    static let shared = LogoGeometry()

    let groups: [LogoGroup]

    private init() {
        guard let url = Bundle.main.url(
            forResource: "charm-particles", withExtension: "json"
        ),
        let data = try? Data(contentsOf: url),
        let document = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
        let rows = document["points"] as? [[NSNumber]] else {
            groups = []
            return
        }
        var grouped: [Int: [LogoPoint]] = [:]
        var colors: [Int: Color] = [:]
        var lightColors: [Int: Color] = [:]
        for row in rows where row.count >= 5 {
            let x = row[0].doubleValue
            let y = row[1].doubleValue
            // Deterministic spatial sampling prevents a dense pixel-grid look.
            let hash = sin(x * 12.9898 + y * 78.233) * 43_758.5453
            guard hash - floor(hash) < 0.29 else { continue }
            let red = row[2].intValue
            let green = row[3].intValue
            let blue = row[4].intValue
            let key = (red >> 3) << 10 | (green >> 3) << 5 | (blue >> 3)
            let phase = x * 0.036 + y * 0.028
            grouped[key, default: []].append(
                LogoPoint(x: x, y: y,
                          phaseSin: sin(phase), phaseCos: cos(phase),
                          xSin: sin(x * 0.036), xCos: cos(x * 0.036),
                          ySin: sin(y * 0.043), yCos: cos(y * 0.043))
            )
            colors[key] = Color(
                red: Double(red) / 255,
                green: Double(green) / 255,
                blue: Double(blue) / 255
            )
            lightColors[key] = Color(
                red: (Double(red) * 0.73 + 121 * 0.27) / 255,
                green: (Double(green) * 0.73 + 63 * 0.27) / 255,
                blue: (Double(blue) * 0.73 + 49 * 0.27) / 255
            )
        }
        groups = grouped.keys.sorted().map {
            LogoGroup(color: colors[$0]!, lightColor: lightColors[$0]!,
                      points: grouped[$0]!)
        }
    }
}

struct ParticleHeadView: View {
    let phase: VoicePhase
    let level: Double
    var paused = false
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var touch: CGPoint?

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 60.0,
                                paused: paused || scenePhase != .active || reduceMotion)) { timeline in
            Canvas(opaque: false, rendersAsynchronously: true) { context, size in
                let scale = min(size.width * 0.76 / 313,
                                size.height * 0.80 / 368)
                let origin = CGPoint(
                    x: (size.width - 313 * scale) / 2,
                    y: (size.height - 368 * scale) / 2
                )
                let energy: Double = switch phase {
                case .ready, .error: 0.12
                case .connecting: 0.18
                case .listening: 0.24
                case .thinking: 0.30
                case .speaking: 0.65
                }
                let signal = min(max(level, 0), 1)
                var response: Double = switch phase {
                case .listening, .speaking: signal
                default: 0
                }
                if reduceMotion { response = 0 }
                // Match the website's coherent motion and let live audio move the dots.
                // The old level changed opacity only and was visually imperceptible.
                let amplitude = reduceMotion ? 0 : 1 + energy * 0.7 + response * 1.5
                let flow = timeline.date.timeIntervalSinceReferenceDate *
                    (0.72 + energy * 0.65)
                let sinFlow = sin(flow), cosFlow = cos(flow)
                let sinSlow = sin(flow * 0.7), cosSlow = cos(flow * 0.7)
                let sinLift = sin(flow * 0.83), cosLift = cos(flow * 0.83)
                let sinPulse = sin(flow * 1.6), cosPulse = cos(flow * 1.6)
                let baseRadius = max(0.8, 1.08 * scale)
                let touchRadius = 84.0
                let touchRadiusSquared = touchRadius * touchRadius
                for group in LogoGeometry.shared.groups {
                    var dots = Path()
                    for point in group.points {
                        let driftX = ((sinFlow * point.yCos + cosFlow * point.ySin) * 2.2
                            + (cosSlow * point.xCos - sinSlow * point.xSin) * 1.7) * amplitude
                        let driftY = (cosLift * point.phaseCos
                            - sinLift * point.phaseSin) * 3.1 * amplitude
                        var x = origin.x + (point.x + driftX) * scale
                        var y = origin.y + (point.y + driftY) * scale
                        if let touch, !reduceMotion {
                            let dx = x - touch.x
                            let dy = y - touch.y
                            // Avoid a square root for nearly every dot during a drag.
                            if abs(dx) < touchRadius, abs(dy) < touchRadius {
                                let distanceSquared = dx * dx + dy * dy
                                if distanceSquared < touchRadiusSquared,
                                   distanceSquared > 0.000_001 {
                                    let distance = sqrt(distanceSquared)
                                    let falloff = 1 - distance / touchRadius
                                    let force = falloff * falloff * 38
                                    x += dx / distance * force
                                    y += dy / distance * force
                                }
                            }
                        }
                        let pulse = reduceMotion ? 0 :
                            (sinPulse * point.phaseCos + cosPulse * point.phaseSin) * 0.10
                        let radius = baseRadius * (1 + pulse + response * 0.08)
                        dots.addEllipse(in: CGRect(
                            x: x - radius, y: y - radius,
                            width: radius * 2, height: radius * 2
                        ))
                    }
                    context.fill(dots, with: .color(
                        (colorScheme == .light ? group.lightColor : group.color).opacity(
                            min(1, 0.89 + response * 0.1)
                        )
                    ))
                }
            }
        }
        .contentShape(Rectangle())
        .gesture(
            DragGesture(minimumDistance: 0)
                .onChanged { touch = $0.location }
                .onEnded { _ in touch = nil }
        )
    }
}
