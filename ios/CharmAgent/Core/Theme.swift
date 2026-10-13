import SwiftUI

enum CharmPalette {
    static func background(light: Bool) -> Color {
        light ? Color(red: 0.984, green: 0.980, blue: 0.976)
              : Color(red: 0.071, green: 0.071, blue: 0.075)
    }

    static func bubble(light: Bool) -> Color {
        light ? Color(red: 0.947, green: 0.944, blue: 0.941)
              : Color(red: 0.145, green: 0.145, blue: 0.153)
    }
}

struct GlassAction: ViewModifier {
    var prominent = false
    var light = true

    @ViewBuilder
    func body(content: Content) -> some View {
        if #available(iOS 26.0, *) {
            if prominent {
                content
                    .buttonStyle(.glassProminent)
                    .tint(light ? Color(red: 0.15, green: 0.15, blue: 0.17)
                                : Color(red: 0.96, green: 0.95, blue: 0.94))
                    .foregroundStyle(light ? .white : .black)
            } else {
                content.buttonStyle(.glass).tint(.primary)
            }
        } else if prominent {
            content
                .buttonStyle(.borderedProminent)
                .tint(light ? Color(red: 0.15, green: 0.15, blue: 0.17)
                            : Color(red: 0.96, green: 0.95, blue: 0.94))
                .foregroundStyle(light ? .white : .black)
        } else {
            content.buttonStyle(.bordered).tint(.primary)
        }
    }
}
