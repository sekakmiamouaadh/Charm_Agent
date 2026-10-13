import SwiftUI

struct AuthView: View {
    @ObservedObject var model: AppModel
    @Environment(\.colorScheme) private var colorScheme
    @State private var creating = false
    @State private var first = ""
    @State private var last = ""
    @State private var email = ""
    @State private var password = ""
    @State private var confirmation = ""
    @State private var revealPassword = false
    @FocusState private var focusedField: Field?

    private var inputColor: Color {
        light ? Color(red: 0.13, green: 0.13, blue: 0.15) : .white
    }

    private var light: Bool { colorScheme == .light }

    private enum Field: Hashable {
        case first, last, email, password, confirmation
    }

    var body: some View {
        GeometryReader { geometry in
            ScrollView {
                VStack(spacing: 0) {
                    HStack {
                        Menu {
                            Button {
                                model.arabic = false
                            } label: {
                                if !model.arabic {
                                    Label("English", systemImage: "checkmark")
                                } else {
                                    Text("English")
                                }
                            }
                            Button {
                                model.arabic = true
                            } label: {
                                if model.arabic {
                                    Label("العربية", systemImage: "checkmark")
                                } else {
                                    Text("العربية")
                                }
                            }
                        } label: {
                            HStack(spacing: 5) {
                                Image(systemName: "globe")
                                    .font(.system(size: 18, weight: .medium))
                                Text(model.arabic ? "ع" : "EN")
                                    .font(.system(size: 12, weight: .semibold))
                            }
                            .frame(height: 30)
                        }
                        .modifier(GlassAction())
                        .accessibilityLabel(label("Change language", "تغيير اللغة"))

                        Spacer()
                        Button { model.toggleAppearance(from: colorScheme) } label: {
                            Image(systemName: light ? "moon" : "sun.max")
                                .font(.system(size: 19, weight: .medium))
                                .frame(width: 30, height: 30)
                        }
                        .modifier(GlassAction())
                        .accessibilityLabel(label("Change appearance", "تغيير المظهر"))
                    }
                    .padding(.top, 16)

                    Spacer(minLength: creating ? 20 : 40)

                    ParticleHeadView(phase: .ready, level: 0.12,
                                     paused: focusedField != nil)
                        .frame(width: creating ? 124 : 164,
                               height: creating ? 140 : 182)
                        .accessibilityLabel("Charm Technology logo")

                    Text(creating ? label("Make yourself at home.", "أنشئ حسابك.")
                                  : label("Welcome home.", "مرحبًا بك في منزلك."))
                        .font(.system(size: creating ? 27 : 31, weight: .semibold))
                        .tracking(-0.9)
                        .multilineTextAlignment(.center)
                        .padding(.top, 15)
                    Text(creating ? label("Create your account to get started.", "أنشئ حسابًا للبدء.")
                                  : label("Your AI home assistant.", "مساعد منزلك الذكي."))
                        .font(.system(size: 14))
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                        .padding(.top, 7)

                    Spacer(minLength: creating ? 24 : 42)

                    VStack(spacing: 15) {
                        if creating {
                            field(label("First name", "الاسم الأول"), focused: focusedField == .first) {
                                TextField(label("First name", "الاسم الأول"), text: $first)
                                    .textContentType(.givenName)
                                    .focused($focusedField, equals: .first)
                                    .submitLabel(.next)
                                    .onSubmit { focusedField = .last }
                            }
                            field(label("Last name", "اسم العائلة"), focused: focusedField == .last) {
                                TextField(label("Last name", "اسم العائلة"), text: $last)
                                    .textContentType(.familyName)
                                    .focused($focusedField, equals: .last)
                                    .submitLabel(.next)
                                    .onSubmit { focusedField = .email }
                            }
                        }
                        field(label("Email", "البريد الإلكتروني"), focused: focusedField == .email) {
                            ZStack(alignment: .leading) {
                                if email.isEmpty && focusedField != .email {
                                    Text("name@example.com")
                                        .foregroundStyle(.primary)
                                        .opacity(0.52)
                                        .allowsHitTesting(false)
                                        .accessibilityHidden(true)
                                }
                                TextField("", text: $email)
                                    .foregroundColor(inputColor)
                                    .tint(inputColor)
                                    .accessibilityLabel(label("Email", "البريد الإلكتروني"))
                                    .accessibilityIdentifier("auth-email")
                                    .keyboardType(.emailAddress)
                                    .textInputAutocapitalization(.never)
                                    .autocorrectionDisabled()
                                    .focused($focusedField, equals: .email)
                                    .submitLabel(.next)
                                    .onSubmit { focusedField = .password }
                            }
                        }
                        field(label("Password", "كلمة المرور"), focused: focusedField == .password) {
                            Group {
                                if revealPassword {
                                    TextField(label("Password", "كلمة المرور"), text: $password)
                                } else {
                                    SecureField(label("Password", "كلمة المرور"), text: $password)
                                }
                            }
                            .textContentType(creating ? .newPassword : .password)
                            .accessibilityIdentifier("auth-password")
                            .focused($focusedField, equals: .password)
                            .submitLabel(creating ? .next : .go)
                            .onSubmit {
                                if creating { focusedField = .confirmation }
                                else { submit() }
                            }
                            Button { revealPassword.toggle() } label: {
                                Image(systemName: revealPassword ? "eye.slash" : "eye")
                                    .foregroundStyle(.secondary)
                            }
                            .accessibilityLabel(revealPassword
                                ? label("Hide password", "إخفاء كلمة المرور")
                                : label("Show password", "إظهار كلمة المرور"))
                        }
                        if creating {
                            field(label("Confirm password", "تأكيد كلمة المرور"), focused: focusedField == .confirmation) {
                                SecureField(label("Confirm password", "تأكيد كلمة المرور"), text: $confirmation)
                                    .textContentType(.newPassword)
                                    .focused($focusedField, equals: .confirmation)
                                    .submitLabel(.go)
                                    .onSubmit { submit() }
                            }
                        }
                    }

                    Button(action: submit) {
                        HStack {
                            Spacer()
                            if model.busy {
                                ProgressView().tint(light ? .white : .black)
                            } else {
                                Text(creating ? label("Create account", "إنشاء حساب")
                                              : label("Sign in", "تسجيل الدخول"))
                                    .font(.system(size: 16, weight: .semibold))
                            }
                            Spacer()
                            Image(systemName: "arrow.right")
                                .font(.system(size: 16, weight: .semibold))
                        }
                        .padding(.horizontal, 21)
                        .frame(height: 44)
                    }
                    .modifier(GlassAction(prominent: true, light: light))
                    .disabled(model.busy)
                    .padding(.top, 23)

                    if let verificationEmail = model.verificationEmail {
                        Text(model.arabic
                             ? "افتح رابط التحقق المُرسل إلى \(verificationEmail)، ثم سجّل الدخول."
                             : "Check \(verificationEmail) for the verification link, then sign in.")
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .multilineTextAlignment(.center)
                            .padding(.top, 18)
                    }

                    Button {
                        withAnimation(.easeInOut(duration: 0.2)) {
                            creating.toggle()
                            focusedField = nil
                            password = ""
                            confirmation = ""
                            model.verificationEmail = nil
                        }
                    } label: {
                        HStack(spacing: 5) {
                            Text(creating ? label("Already have an account?", "لديك حساب؟")
                                          : label("New here?", "مستخدم جديد؟"))
                                .foregroundStyle(.secondary)
                            Text(creating ? label("Sign in", "تسجيل الدخول")
                                          : label("Create an account", "إنشاء حساب"))
                                .fontWeight(.semibold)
                        }
                        .font(.system(size: 14))
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("auth-switch-mode")
                    .padding(.top, 22)

                    if creating {
                        Text(label("Confirm your email to start · 15 minutes of voice daily",
                                   "أكّد بريدك الإلكتروني للبدء · ١٥ دقيقة صوتية يوميًا"))
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                            .padding(.top, 18)
                    }
                    Spacer(minLength: 34)
                }
                .padding(.horizontal, 26)
                .padding(.bottom, 24)
                .frame(maxWidth: 460)
                .frame(maxWidth: .infinity)
                .frame(minHeight: geometry.size.height, alignment: .top)
            }
            .scrollDismissesKeyboard(.interactively)
            .background(CharmPalette.background(light: light).ignoresSafeArea())
        }
    }

    private func label(_ english: String, _ arabic: String) -> String {
        model.arabic ? arabic : english
    }

    private func field<Content: View>(_ label: String, focused: Bool,
                                     @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(label)
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: model.arabic ? .trailing : .leading)
                .padding(.horizontal, 3)
            HStack(spacing: 9) {
                content().font(.system(size: 16))
            }
            .padding(.horizontal, 17)
            .frame(height: 54)
            .background {
                RoundedRectangle(cornerRadius: 17)
                    .fill(CharmPalette.bubble(light: light))
            }
            .overlay {
                RoundedRectangle(cornerRadius: 17)
                    .strokeBorder(inputColor.opacity(focused ? 0.28 : 0.06), lineWidth: 1)
            }
        }
        .accessibilityElement(children: .contain)
    }

    private func submit() {
        guard !email.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              !password.isEmpty else {
            model.alert = label("Enter your email and password.",
                                "أدخل بريدك الإلكتروني وكلمة المرور.")
            return
        }
        if creating, first.isEmpty || last.isEmpty || confirmation.isEmpty {
            model.alert = label("Complete all account fields.", "أكمل جميع بيانات الحساب.")
            return
        }
        focusedField = nil
        Task {
            if creating {
                await model.signUp(first: first, last: last, email: email,
                                   password: password, confirmation: confirmation)
                if model.verificationEmail != nil {
                    password = ""
                    confirmation = ""
                    withAnimation(.easeInOut(duration: 0.2)) { creating = false }
                }
            } else {
                await model.signIn(email: email, password: password)
                if model.signedIn { password = "" }
            }
        }
    }
}
