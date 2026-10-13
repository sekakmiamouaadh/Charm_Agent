import CryptoKit
import Foundation
import Matter
import Security

enum MatterIdentityError: LocalizedError {
    case keychain(OSStatus), invalidStoredIdentity, randomFailed

    var errorDescription: String? {
        switch self {
        case .keychain: "Charm could not access its Matter credentials in Keychain."
        case .invalidStoredIdentity: "Charm's saved Matter identity is incomplete. Do not reset it without removing paired devices first."
        case .randomFailed: "Charm could not create a secure Matter identity."
        }
    }
}

private struct MatterFabricSecrets: Codable {
    let fabricID: UInt64
    let ipk: Data
}

struct MatterIdentity {
    let fabricID: UInt64
    let ipk: Data
    let keypair: MatterKeypair

    static func accountKey(_ email: String) -> String {
        let canonical = email.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let digest = SHA256.hash(data: Data(canonical.utf8))
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    static func loadOrCreate(account: String) throws -> MatterIdentity {
        let key = accountKey(account)
        let tag = Data("net.charmtechnology.matter.root.\(key)".utf8)
        let service = "net.charmtechnology.matter.fabric.\(key)"
        let item: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: "identity",
        ]
        var read = item
        read[kSecReturnData as String] = true
        read[kSecMatchLimit as String] = kSecMatchLimitOne
        var output: CFTypeRef?
        let status = SecItemCopyMatching(read as CFDictionary, &output)
        if status == errSecSuccess {
            guard let bytes = output as? Data,
                  let secrets = try? JSONDecoder().decode(MatterFabricSecrets.self, from: bytes),
                  secrets.ipk.count == 16,
                  let privateKey = findKey(tag: tag) else {
                throw MatterIdentityError.invalidStoredIdentity
            }
            return MatterIdentity(fabricID: secrets.fabricID, ipk: secrets.ipk,
                                  keypair: MatterKeypair(privateKey: privateKey))
        }
        guard status == errSecItemNotFound else { throw MatterIdentityError.keychain(status) }
        // Never silently replace a root key. That would orphan devices already
        // commissioned onto its fabric.
        if findKey(tag: tag) != nil { throw MatterIdentityError.invalidStoredIdentity }
        var ipk = Data(count: 16)
        let randomStatus = ipk.withUnsafeMutableBytes { buffer in
            SecRandomCopyBytes(kSecRandomDefault, buffer.count, buffer.baseAddress!)
        }
        guard randomStatus == errSecSuccess else { throw MatterIdentityError.randomFailed }
        let attributes: [String: Any] = [
            kSecAttrKeyType as String: kSecAttrKeyTypeECSECPrimeRandom,
            kSecAttrKeySizeInBits as String: 256,
            kSecPrivateKeyAttrs as String: [
                kSecAttrIsPermanent as String: true,
                kSecAttrApplicationTag as String: tag,
                kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            ],
        ]
        var keyError: Unmanaged<CFError>?
        guard let privateKey = SecKeyCreateRandomKey(attributes as CFDictionary, &keyError) else {
            throw MatterIdentityError.randomFailed
        }
        let secrets = MatterFabricSecrets(fabricID: UInt64.random(in: 1...0xFFFF_FFFF_FFFF), ipk: ipk)
        var save = item
        save[kSecValueData as String] = try JSONEncoder().encode(secrets)
        save[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let saveStatus = SecItemAdd(save as CFDictionary, nil)
        guard saveStatus == errSecSuccess else { throw MatterIdentityError.keychain(saveStatus) }
        return MatterIdentity(fabricID: secrets.fabricID, ipk: secrets.ipk,
                              keypair: MatterKeypair(privateKey: privateKey))
    }

    private static func findKey(tag: Data) -> SecKey? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassKey,
            kSecAttrKeyType as String: kSecAttrKeyTypeECSECPrimeRandom,
            kSecAttrApplicationTag as String: tag,
            kSecReturnRef as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var result: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess else { return nil }
        guard let result, CFGetTypeID(result) == SecKeyGetTypeID() else { return nil }
        return (result as! SecKey)
    }
}

final class MatterKeypair: NSObject, MTRKeypair {
    private let privateKey: SecKey

    init(privateKey: SecKey) { self.privateKey = privateKey }

    func copyPublicKey() -> SecKey { SecKeyCopyPublicKey(privateKey)! }

    func signMessageECDSA_DER(_ message: Data) -> Data {
        var error: Unmanaged<CFError>?
        guard let signed = SecKeyCreateSignature(privateKey,
            .ecdsaSignatureMessageX962SHA256, message as CFData, &error) else {
            return Data() // Matter rejects an invalid signature; never use a fallback key.
        }
        return signed as Data
    }
}

/// MTRStorage can call from arbitrary threads. Atomic file writes avoid a
/// half-written fabric record if iOS suspends the app during commissioning.
final class MatterDiskStorage: NSObject, MTRStorage {
    private let lock = NSLock()
    private let directory: URL

    override init() {
        directory = FileManager.default.urls(for: .applicationSupportDirectory,
                                              in: .userDomainMask)[0]
            .appendingPathComponent("CharmMatterController", isDirectory: true)
        super.init()
        try? FileManager.default.createDirectory(at: directory,
                                                  withIntermediateDirectories: true)
    }

    private func file(for key: String) -> URL {
        let digest = SHA256.hash(data: Data(key.utf8))
        let name = digest.map { String(format: "%02x", $0) }.joined()
        return directory.appendingPathComponent(name, isDirectory: false)
    }

    func storageData(forKey key: String) -> Data? {
        lock.lock(); defer { lock.unlock() }
        return try? Data(contentsOf: file(for: key))
    }

    func setStorageData(_ value: Data, forKey key: String) -> Bool {
        lock.lock(); defer { lock.unlock() }
        do { try value.write(to: file(for: key), options: .atomic); return true }
        catch { return false }
    }

    func removeStorageData(forKey key: String) -> Bool {
        lock.lock(); defer { lock.unlock() }
        let path = file(for: key)
        guard FileManager.default.fileExists(atPath: path.path) else { return true }
        do { try FileManager.default.removeItem(at: path); return true }
        catch { return false }
    }
}
