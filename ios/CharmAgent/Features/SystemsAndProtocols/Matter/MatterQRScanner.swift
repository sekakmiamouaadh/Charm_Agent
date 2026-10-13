import AVFoundation
import SwiftUI
import UIKit

struct MatterQRScanner: UIViewRepresentable {
    let onCode: (String) -> Void

    func makeCoordinator() -> Coordinator { Coordinator(onCode: onCode) }

    func makeUIView(context: Context) -> ScannerView {
        let view = ScannerView()
        guard let camera = AVCaptureDevice.default(for: .video),
              let input = try? AVCaptureDeviceInput(device: camera),
              view.session.canAddInput(input) else { return view }
        view.session.addInput(input)
        let output = AVCaptureMetadataOutput()
        guard view.session.canAddOutput(output) else { return view }
        view.session.addOutput(output)
        output.setMetadataObjectsDelegate(context.coordinator, queue: .main)
        output.metadataObjectTypes = [.qr]
        DispatchQueue.global(qos: .userInitiated).async { view.session.startRunning() }
        return view
    }

    func updateUIView(_ view: ScannerView, context: Context) {}

    static func dismantleUIView(_ view: ScannerView, coordinator: Coordinator) {
        DispatchQueue.global(qos: .userInitiated).async { view.session.stopRunning() }
    }

    final class ScannerView: UIView {
        let session = AVCaptureSession()
        override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
        override init(frame: CGRect) {
            super.init(frame: frame)
            (layer as? AVCaptureVideoPreviewLayer)?.session = session
            (layer as? AVCaptureVideoPreviewLayer)?.videoGravity = .resizeAspectFill
        }
        required init?(coder: NSCoder) { fatalError("init(coder:) unavailable") }
    }

    final class Coordinator: NSObject, AVCaptureMetadataOutputObjectsDelegate {
        let onCode: (String) -> Void
        private var scanned = false
        init(onCode: @escaping (String) -> Void) { self.onCode = onCode }
        func metadataOutput(_ output: AVCaptureMetadataOutput,
                            didOutput metadataObjects: [AVMetadataObject],
                            from connection: AVCaptureConnection) {
            guard !scanned,
                  let qr = metadataObjects.first as? AVMetadataMachineReadableCodeObject,
                  let value = qr.stringValue,
                  value.hasPrefix("MT:") else { return }
            scanned = true
            onCode(value)
        }
    }
}
