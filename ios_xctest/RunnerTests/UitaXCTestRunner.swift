import Foundation
import Network
import UIKit
import XCTest

/// Clean-room persistent XCTest HTTP runner for ui-test-actions.
///
/// Serves loopback HTTP/1.1 requests over Network.framework (`NWListener`) so that
/// ui-test-actions can:
/// 1. Traverse cross-process `AXRemoteElement` hierarchies (e.g. `UIDocumentPickerViewController`,
///    `PHPickerViewController`, `com.apple.DocumentsApp`, `com.apple.DocumentManagerUICore`)
///    via `XCUIApplication.snapshot()` WITHOUT calling `.activate()` on system hosts.
/// 2. Drive physical iOS devices (iOS 17+) and Simulators via native `XCUICoordinate` & `XCUIScreen`.
final class UitaXCTestRunner: XCTestCase {
    private let stopLock = NSLock()
    private var _shouldStop = false
    private let startTime = Date()
    private var listener: NWListener?
    private let serverQueue = DispatchQueue(label: "dev.uitest.xctest.server")
    private var authToken: String = ""
    private var defaultBundleId: String = ""
    private var appCache: [String: XCUIApplication] = [:]

    private func cachedApp(_ bundleId: String) -> XCUIApplication {
        if let existing = appCache[bundleId] {
            return existing
        }
        let app = XCUIApplication(bundleIdentifier: bundleId)
        appCache[bundleId] = app
        return app
    }

    private var shouldStop: Bool {
        get {
            stopLock.lock()
            defer { stopLock.unlock() }
            return _shouldStop
        }
        set {
            stopLock.lock()
            _shouldStop = newValue
            stopLock.unlock()
        }
    }

    private static let remoteSystemBundles: [String] = [
        "com.apple.DocumentManagerUICore.Service",
        "com.apple.DocumentManagerUICore.DocBrowser",
        "com.apple.DocumentManager.Service",
        "com.apple.DocumentsApp",
        "com.apple.DocumentManagerUICore",
        "com.apple.UIKit.DocumentBrowser",
        "com.apple.FileProviderUI",
        "com.apple.mobileslideshow",
        "com.apple.mobileslideshow.photospicker",
        "com.apple.Photos.PhotosPicker",
        "com.apple.PhotosUIService",
        "com.apple.SharingViewService",
        "com.apple.UIKit.ShareUI",
        "com.apple.ShareSheet",
        "com.apple.camera",
        "com.apple.CameraViewService",
        "com.apple.QuickLookUIService",
        "com.apple.SafariViewService",
        "com.apple.PassbookUIService",
        "com.apple.springboard",
    ]

    override func setUpWithError() throws {
        continueAfterFailure = true
    }

    override func record(_ issue: XCTIssue) {
        // Suppress transient accessibility snapshot issues so the persistent runner stays alive.
        NSLog("UITA_XCTEST_ISSUE: %@", issue.compactDescription)
    }

    func testServeForever() throws {
        let env = ProcessInfo.processInfo.environment
        let portNum = UInt16(env["UITA_XCTEST_PORT"] ?? "8199") ?? 8199
        self.authToken = env["UITA_XCTEST_TOKEN"] ?? ""
        self.defaultBundleId = env["UITA_TARGET_BUNDLE_ID"] ?? ""

        let params = NWParameters.tcp
        params.allowLocalEndpointReuse = true
        if let tcpOptions = params.defaultProtocolStack.transportProtocol as? NWProtocolTCP.Options {
            tcpOptions.noDelay = true
        }
        guard let nwPort = NWEndpoint.Port(rawValue: portNum) else {
            XCTFail("Invalid port \(portNum)")
            return
        }
        if authToken.isEmpty {
            params.requiredInterfaceType = .loopback
        }
        let listener = try NWListener(using: params, on: nwPort)
        self.listener = listener

        listener.stateUpdateHandler = { state in
            switch state {
            case .ready:
                NSLog("UITA_XCTEST_READY port=%u", portNum)
                print("UITA_XCTEST_READY port=\(portNum)")
                fflush(stdout)
            case .failed(let err):
                NSLog("UITA_XCTEST_FAILED: %@", String(describing: err))
                self.shouldStop = true
            default:
                break
            }
        }

        listener.newConnectionHandler = { [weak self] conn in
            self?.handleConnection(conn)
        }
        listener.start(queue: serverQueue)

        while !shouldStop {
            RunLoop.current.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
        }
        listener.cancel()
    }

    private static let protocolVersion = 2
    private static let maxKeepAliveRequests = 256
    private static let firstRequestTimeoutSeconds: TimeInterval = 15.0
    private static let keepAliveIdleSeconds: TimeInterval = 60.0
    private static let headerTerminator = Data("\r\n\r\n".utf8)
    private static let priorityRemoteHosts: [String] = [
        "com.apple.DocumentManagerUICore.Service",
        "com.apple.DocumentsApp",
        "com.apple.DocumentManagerUICore",
        "com.apple.FileProviderUI",
        "com.apple.mobileslideshow",
        "com.apple.mobileslideshow.photospicker",
        "com.apple.Photos.PhotosPicker",
        "com.apple.PhotosUIService",
        "com.apple.SharingViewService",
        "com.apple.UIKit.ShareUI",
        "com.apple.ShareSheet",
        "com.apple.camera",
        "com.apple.CameraViewService",
        "com.apple.springboard",
    ]
    private static let defaultOrderedRemoteHosts: [String] = {
        var ordered: [String] = []
        var seen = Set<String>()
        for c in priorityRemoteHosts + remoteSystemBundles {
            if !c.isEmpty && seen.insert(c).inserted {
                ordered.append(c)
            }
        }
        return ordered
    }()

    private var runnerHash: String {
        if let h = Bundle.main.infoDictionary?["UitaRunnerHash"] as? String, !h.isEmpty {
            return h
        }
        if let h = Bundle(for: UitaXCTestRunner.self).infoDictionary?["UitaRunnerHash"] as? String, !h.isEmpty {
            return h
        }
        return ""
    }

    private var runnerBundleId: String {
        (Bundle.main.infoDictionary?["CFBundleIdentifier"] as? String) ?? ""
    }

    private var runnerBundleVersion: String {
        (Bundle.main.infoDictionary?["CFBundleVersion"] as? String) ?? ""
    }

    private func handleConnection(_ conn: NWConnection) {
        conn.start(queue: serverQueue)
        readRequest(conn: conn, buffer: Data(), handledCount: 0, deadline: nil)
    }

    private func readRequest(conn: NWConnection, buffer: Data, handledCount: Int, deadline: DispatchWorkItem?) {
        let activeTimer: DispatchWorkItem
        if let existing = deadline {
            activeTimer = existing
        } else {
            let timeout = handledCount == 0 ? Self.firstRequestTimeoutSeconds : Self.keepAliveIdleSeconds
            let timer = DispatchWorkItem { [weak conn] in
                conn?.cancel()
            }
            serverQueue.asyncAfter(deadline: .now() + timeout, execute: timer)
            activeTimer = timer
        }

        // Check if a complete pipelined/buffered request is already in `buffer`.
        if let parsed = Self.tryParseHTTPRequest(from: buffer) {
            activeTimer.cancel()
            if parsed.unsupportedTransferEncoding {
                self.sendJSON(conn, status: 501, object: ["ok": false, "error": "transfer_encoding_unsupported"], keepAlive: false)
                return
            }
            if parsed.invalid {
                conn.cancel()
                return
            }
            self.dispatchHTTP(
                conn: conn,
                method: parsed.method,
                target: parsed.target,
                httpVersion: parsed.httpVersion,
                headers: parsed.headers,
                body: parsed.body,
                remainder: parsed.remainder,
                handledCount: handledCount
            )
            return
        }

        conn.receive(minimumIncompleteLength: 1, maximumLength: 262_144) { [weak self] chunk, _, isComplete, error in
            guard let self = self else {
                activeTimer.cancel()
                conn.cancel()
                return
            }
            var data = buffer
            if let chunk = chunk {
                data.append(chunk)
            }
            guard data.count <= 1_048_576 else {
                activeTimer.cancel()
                conn.cancel()
                return
            }
            if let parsed = Self.tryParseHTTPRequest(from: data) {
                activeTimer.cancel()
                if parsed.unsupportedTransferEncoding {
                    self.sendJSON(conn, status: 501, object: ["ok": false, "error": "transfer_encoding_unsupported"], keepAlive: false)
                    return
                }
                if parsed.invalid {
                    conn.cancel()
                    return
                }
                self.dispatchHTTP(
                    conn: conn,
                    method: parsed.method,
                    target: parsed.target,
                    httpVersion: parsed.httpVersion,
                    headers: parsed.headers,
                    body: parsed.body,
                    remainder: parsed.remainder,
                    handledCount: handledCount
                )
                return
            }
            if isComplete || error != nil {
                activeTimer.cancel()
                conn.cancel()
                return
            }
            self.readRequest(conn: conn, buffer: data, handledCount: handledCount, deadline: activeTimer)
        }
    }

    private struct ParsedHTTPRequest {
        let invalid: Bool
        let unsupportedTransferEncoding: Bool
        let method: String
        let target: String
        let httpVersion: String
        let headers: [String: String]
        let body: Data
        let remainder: Data
    }

    private static func tryParseHTTPRequest(from data: Data) -> ParsedHTTPRequest? {
        guard let headerRange = data.range(of: Self.headerTerminator) else {
            return nil
        }
        let headerData = data.subdata(in: 0..<headerRange.lowerBound)
        let bodyStart = headerRange.upperBound
        let headerStr = String(data: headerData, encoding: .utf8) ?? ""
        let lines = headerStr.components(separatedBy: "\r\n")
        var contentLength = 0
        var headers: [String: String] = [:]
        for line in lines.dropFirst() {
            if let idx = line.firstIndex(of: ":") {
                let k = line[..<idx].trimmingCharacters(in: .whitespaces).lowercased()
                let v = line[line.index(after: idx)...].trimmingCharacters(in: .whitespaces)
                if k == "transfer-encoding" {
                    return ParsedHTTPRequest(
                        invalid: true, unsupportedTransferEncoding: true,
                        method: "", target: "", httpVersion: "HTTP/1.1",
                        headers: [:], body: Data(), remainder: Data()
                    )
                }
                if k == "content-length" {
                    guard headers[k] == nil, let n = Int(v), n >= 0, n <= 1_048_576 - bodyStart else {
                        return ParsedHTTPRequest(
                            invalid: true, unsupportedTransferEncoding: false,
                            method: "", target: "", httpVersion: "HTTP/1.1",
                            headers: [:], body: Data(), remainder: Data()
                        )
                    }
                    contentLength = n
                }
                headers[k] = v
            }
        }
        guard data.count - bodyStart >= contentLength else {
            return nil
        }
        let bodyEnd = bodyStart + contentLength
        let body = data.subdata(in: bodyStart..<bodyEnd)
        let remainder = bodyEnd < data.count ? data.subdata(in: bodyEnd..<data.count) : Data()
        let reqLine = lines.first ?? "GET / HTTP/1.1"
        let parts = reqLine.split(separator: " ")
        let method = parts.count > 0 ? String(parts[0]) : "GET"
        let target = parts.count > 1 ? String(parts[1]) : "/"
        let httpVersion = parts.count > 2 ? String(parts[2]).uppercased() : "HTTP/1.1"
        return ParsedHTTPRequest(
            invalid: false, unsupportedTransferEncoding: false,
            method: method, target: target, httpVersion: httpVersion,
            headers: headers, body: body, remainder: remainder
        )
    }

    private func verifyToken(_ headers: [String: String]) -> Bool {
        if authToken.isEmpty { return true }
        guard let provided = headers["x-uita-token"], provided.utf8.count == authToken.utf8.count else {
            return false
        }
        var diff: UInt8 = 0
        for (a, b) in zip(provided.utf8, authToken.utf8) {
            diff |= (a ^ b)
        }
        return diff == 0
    }

    private func sendJSON(
        _ conn: NWConnection,
        status: Int,
        object: [String: Any],
        keepAlive: Bool = false,
        remainder: Data = Data(),
        handledCount: Int = 0,
        stopAfterSend: Bool = false
    ) {
        let body = (try? JSONSerialization.data(withJSONObject: object, options: [])) ?? Data("{}".utf8)
        sendRaw(
            conn,
            status: status,
            contentType: "application/json",
            body: body,
            keepAlive: keepAlive,
            remainder: remainder,
            handledCount: handledCount,
            stopAfterSend: stopAfterSend
        )
    }

    private func sendRaw(
        _ conn: NWConnection,
        status: Int,
        contentType: String,
        body: Data,
        keepAlive: Bool = false,
        remainder: Data = Data(),
        handledCount: Int = 0,
        stopAfterSend: Bool = false
    ) {
        let reason: String
        switch status {
        case 200: reason = "OK"
        case 400: reason = "Bad Request"
        case 401: reason = "Unauthorized"
        case 404: reason = "Not Found"
        case 501: reason = "Not Implemented"
        default: reason = "Internal Server Error"
        }
        let canKeepAlive = keepAlive && !stopAfterSend && status == 200 && !shouldStop && (handledCount + 1) < Self.maxKeepAliveRequests
        let connHeader = canKeepAlive
            ? "Connection: keep-alive\r\nKeep-Alive: timeout=\(Int(Self.keepAliveIdleSeconds)), max=\(Self.maxKeepAliveRequests)"
            : "Connection: close"
        let head = "HTTP/1.1 \(status) \(reason)\r\nContent-Type: \(contentType)\r\nContent-Length: \(body.count)\r\n\(connHeader)\r\n\r\n"
        let headData = Data(head.utf8)
        var packet = Data(capacity: headData.count + body.count)
        packet.append(headData)
        packet.append(body)
        conn.send(content: packet, completion: .contentProcessed { [weak self] sendErr in
            guard let self = self else {
                conn.cancel()
                return
            }
            if stopAfterSend {
                conn.cancel()
                self.shouldStop = true
                return
            }
            guard canKeepAlive, sendErr == nil else {
                conn.cancel()
                return
            }
            self.serverQueue.async {
                self.readRequest(conn: conn, buffer: remainder, handledCount: handledCount + 1, deadline: nil)
            }
        })
    }

    private func parseQuery(_ target: String) -> (String, [String: String]) {
        guard let comps = URLComponents(string: "http://localhost" + target) else {
            return (target, [:])
        }
        var q: [String: String] = [:]
        for item in comps.queryItems ?? [] {
            q[item.name] = item.value ?? ""
        }
        return (comps.path, q)
    }

    private func dispatchHTTP(
        conn: NWConnection,
        method: String,
        target: String,
        httpVersion: String,
        headers: [String: String],
        body: Data,
        remainder: Data,
        handledCount: Int
    ) {
        let connTokens = (headers["connection"] ?? "").lowercased()
        let keepAlive: Bool
        if httpVersion == "HTTP/1.0" {
            keepAlive = connTokens.contains("keep-alive") && !connTokens.contains("close")
        } else {
            keepAlive = !connTokens.contains("close")
        }

        if !verifyToken(headers) {
            sendJSON(conn, status: 401, object: ["ok": false, "error": "unauthorized"], keepAlive: false)
            return
        }
        let (path, query) = parseQuery(target)
        let jsonBody: [String: Any] = body.isEmpty
            ? [:]
            : ((try? JSONSerialization.jsonObject(with: body, options: [])) as? [String: Any] ?? [:])

        if path == "/health" {
            let up = Int(Date().timeIntervalSince(startTime) * 1000)
            sendJSON(
                conn,
                status: 200,
                object: [
                    "ok": true,
                    "engine": "ios_xctest",
                    "protocol_version": Self.protocolVersion,
                    "keep_alive": true,
                    "runner_hash": runnerHash,
                    "bundle_id": runnerBundleId,
                    "bundle_version": runnerBundleVersion,
                    "uptime_ms": up,
                ],
                keepAlive: keepAlive,
                remainder: remainder,
                handledCount: handledCount
            )
            return
        }
        if path == "/shutdown" {
            sendJSON(conn, status: 200, object: ["ok": true, "closing": true], keepAlive: false, stopAfterSend: true)
            return
        }

        // Execute XCTest API calls synchronously on the main thread.
        DispatchQueue.main.async { [weak self] in
            guard let self = self else {
                conn.cancel()
                return
            }
            switch (method, path) {
            case ("GET", "/snapshot"):
                let bundleId = query["bundle_id"] ?? self.defaultBundleId
                let includeRemote = (query["include_remote"] ?? "1") != "0"
                let maxDepth = Int(query["max_depth"] ?? "48") ?? 48
                let budgetMs = Int(query["budget_ms"] ?? "2500") ?? 2500
                let extraRaw = query["extra_bundles"] ?? ""
                let extraBundles = extraRaw.isEmpty
                    ? []
                    : extraRaw.split(separator: ",").map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
                let payload = autoreleasepool {
                    self.captureSnapshot(bundleId: bundleId, includeRemote: includeRemote, maxDepth: maxDepth, extraBundles: extraBundles, budgetMs: budgetMs)
                }
                self.sendJSON(conn, status: 200, object: payload, keepAlive: keepAlive, remainder: remainder, handledCount: handledCount)

            case ("GET", "/screenshot"):
                let fmt = (query["format"] ?? "png").lowercased()
                let rawScale = Double(query["scale"] ?? "1.0") ?? 1.0
                let scale = max(0.25, min(1.0, rawScale))
                let rawQuality = Double(query["quality"] ?? "80") ?? 80.0
                let quality = CGFloat(max(20.0, min(98.0, rawQuality)) / 100.0)
                let encoded: (String, Data)? = autoreleasepool {
                    let shot = XCUIScreen.main.screenshot()
                    if fmt != "jpeg" && fmt != "jpg" && scale >= 0.99 {
                        return ("image/png", shot.pngRepresentation)
                    }
                    let img = shot.image
                    let pixelWidth = img.cgImage.map { CGFloat($0.width) } ?? (img.size.width * img.scale)
                    let pixelHeight = img.cgImage.map { CGFloat($0.height) } ?? (img.size.height * img.scale)

                    func renderScaledPixelImage(_ factor: Double) -> UIImage {
                        let targetSize = CGSize(
                            width: max(1, round(pixelWidth * CGFloat(factor))),
                            height: max(1, round(pixelHeight * CGFloat(factor)))
                        )
                        let rendererFormat = UIGraphicsImageRendererFormat()
                        rendererFormat.scale = 1.0
                        rendererFormat.opaque = true
                        rendererFormat.preferredRange = .standard
                        let renderer = UIGraphicsImageRenderer(size: targetSize, format: rendererFormat)
                        return renderer.image { _ in
                            img.draw(in: CGRect(origin: .zero, size: targetSize))
                        }
                    }

                    if fmt == "jpeg" || fmt == "jpg" {
                        let targetImg = scale < 0.99 ? renderScaledPixelImage(scale) : img
                        guard let jpg = targetImg.jpegData(compressionQuality: quality) else {
                            return nil
                        }
                        return ("image/jpeg", jpg)
                    } else {
                        let resized = renderScaledPixelImage(scale)
                        guard let png = resized.pngData() else {
                            return nil
                        }
                        return ("image/png", png)
                    }
                }
                guard let (contentType, bodyData) = encoded else {
                    let errName = (fmt == "jpeg" || fmt == "jpg") ? "jpeg_encode_failed" : "png_encode_failed"
                    self.sendJSON(conn, status: 500, object: ["ok": false, "error": errName], keepAlive: false)
                    return
                }
                self.sendRaw(conn, status: 200, contentType: contentType, body: bodyData, keepAlive: keepAlive, remainder: remainder, handledCount: handledCount)

            case ("POST", "/tap"):
                guard let x = jsonBody["x"] as? Double ?? (jsonBody["x"] as? Int).map(Double.init),
                      let y = jsonBody["y"] as? Double ?? (jsonBody["y"] as? Int).map(Double.init) else {
                    self.sendJSON(conn, status: 400, object: ["ok": false, "error": "missing x/y"], keepAlive: false)
                    return
                }
                let t0 = Date()
                let duration = jsonBody["duration"] as? Double ?? 0.0
                let count = max(1, jsonBody["count"] as? Int ?? 1)
                let reqBundleId = (jsonBody["bundle_id"] as? String) ?? ""
                let targetInfo = jsonBody["target"] as? [String: Any]
                let targetOwner = (targetInfo?["owner_app"] as? String) ?? ""
                let effectiveBundleId = !targetOwner.isEmpty ? targetOwner : (!reqBundleId.isEmpty ? reqBundleId : self.defaultBundleId)

                var dispatchMethod = "xcui_coordinate_tap"
                var targetBundleUsed = effectiveBundleId.isEmpty ? "com.apple.springboard" : effectiveBundleId
                var injectedSequences = 1
                var matchedModal: [String: Any]? = nil
                var modalCheckMs = 0.0

                // When target explicitly reports in_modal == false, skip modal queries and dispatch
                // directly via SpringBoard screen coordinates so externally-launched Compose/UIKit
                // apps reliably receive taps without XCTest quiescence drops or 8x modal IPC overhead.
                let explicitNonModal = (targetInfo?["in_modal"] as? Bool) == false
                let tModal = Date()
                let modalMatch: ModalButtonMatch? = (duration < 0.15 && count == 1 && !explicitNonModal)
                    ? self.findModalButton(bundleId: effectiveBundleId, x: x, y: y, target: targetInfo)
                    : nil
                if !explicitNonModal {
                    modalCheckMs = round(Date().timeIntervalSince(tModal) * 1000.0 * 100.0) / 100.0
                }

                let tDispatch = Date()
                if let modalMatch = modalMatch {
                    modalMatch.button.tap()
                    dispatchMethod = "xcui_modal_element_tap"
                    targetBundleUsed = modalMatch.bundleId
                    injectedSequences = 1
                    matchedModal = [
                        "container": modalMatch.containerType,
                        "label": modalMatch.label,
                    ]
                } else {
                    let (coord, method, resolvedBundle) = self.screenCoordinate(x: x, y: y)
                    dispatchMethod = method
                    targetBundleUsed = resolvedBundle
                    if duration >= 0.15 {
                        coord.press(forDuration: duration)
                        injectedSequences = 1
                    } else if count == 2 {
                        coord.doubleTap()
                        injectedSequences = 2
                    } else if count > 2 {
                        for _ in 0..<count {
                            coord.tap()
                        }
                        injectedSequences = count
                    } else {
                        coord.tap()
                        injectedSequences = 1
                    }
                }
                let dispatchMs = round(Date().timeIntervalSince(tDispatch) * 1000.0 * 100.0) / 100.0
                let elapsedMs = round(Date().timeIntervalSince(t0) * 1000.0 * 100.0) / 100.0
                var resp: [String: Any] = [
                    "ok": true,
                    "x": x,
                    "y": y,
                    "count": count,
                    "injected_touch_sequences": injectedSequences,
                    "dispatch_method": dispatchMethod,
                    "target_bundle_id": targetBundleUsed,
                    "modal_check_ms": modalCheckMs,
                    "dispatch_ms": dispatchMs,
                    "elapsed_ms": elapsedMs,
                ]
                if let mm = matchedModal {
                    resp["matched_modal"] = mm
                }
                self.sendJSON(conn, status: 200, object: resp, keepAlive: keepAlive, remainder: remainder, handledCount: handledCount)

            case ("POST", "/drag"):
                guard let x1 = jsonBody["x"] as? Double ?? (jsonBody["x"] as? Int).map(Double.init),
                      let y1 = jsonBody["y"] as? Double ?? (jsonBody["y"] as? Int).map(Double.init),
                      let x2 = jsonBody["end_x"] as? Double ?? (jsonBody["end_x"] as? Int).map(Double.init),
                      let y2 = jsonBody["end_y"] as? Double ?? (jsonBody["end_y"] as? Int).map(Double.init) else {
                    self.sendJSON(conn, status: 400, object: ["ok": false, "error": "missing drag coordinates"], keepAlive: false)
                    return
                }
                let t0 = Date()
                let hold = jsonBody["hold"] as? Double ?? 0.05
                let (start, _, _) = self.screenCoordinate(x: x1, y: y1, bundleId: self.defaultBundleId)
                let (end, _, _) = self.screenCoordinate(x: x2, y: y2, bundleId: self.defaultBundleId)
                start.press(forDuration: max(0.05, hold), thenDragTo: end)
                let elapsedMs = round(Date().timeIntervalSince(t0) * 1000.0 * 100.0) / 100.0
                self.sendJSON(conn, status: 200, object: ["ok": true, "elapsed_ms": elapsedMs], keepAlive: keepAlive, remainder: remainder, handledCount: handledCount)

            case ("POST", "/type"):
                guard let text = jsonBody["text"] as? String else {
                    self.sendJSON(conn, status: 400, object: ["ok": false, "error": "missing text"], keepAlive: false)
                    return
                }
                let t0 = Date()
                let bundleId = (jsonBody["bundle_id"] as? String) ?? self.defaultBundleId
                let app = bundleId.isEmpty ? XCUIApplication() : self.cachedApp(bundleId)
                app.typeText(text)
                let elapsedMs = round(Date().timeIntervalSince(t0) * 1000.0 * 100.0) / 100.0
                self.sendJSON(conn, status: 200, object: ["ok": true, "elapsed_ms": elapsedMs], keepAlive: keepAlive, remainder: remainder, handledCount: handledCount)

            case ("POST", "/button"):
                let name = (jsonBody["name"] as? String ?? "home").lowercased()
                if name == "home" {
                    XCUIDevice.shared.press(.home)
                }
                #if !targetEnvironment(simulator)
                if name == "volume_up" {
                    XCUIDevice.shared.press(.volumeUp)
                } else if name == "volume_down" {
                    XCUIDevice.shared.press(.volumeDown)
                }
                #endif
                self.sendJSON(conn, status: 200, object: ["ok": true, "name": name], keepAlive: keepAlive, remainder: remainder, handledCount: handledCount)

            case ("POST", "/orientation"):
                let orient = (jsonBody["orientation"] as? String ?? "portrait").lowercased()
                switch orient {
                case "portrait": XCUIDevice.shared.orientation = .portrait
                case "landscape": XCUIDevice.shared.orientation = .landscapeLeft
                case "reverse_landscape": XCUIDevice.shared.orientation = .landscapeRight
                case "reverse_portrait": XCUIDevice.shared.orientation = .portraitUpsideDown
                default: break
                }
                self.sendJSON(conn, status: 200, object: ["ok": true, "orientation": orient], keepAlive: keepAlive, remainder: remainder, handledCount: handledCount)

            default:
                self.sendJSON(conn, status: 404, object: ["ok": false, "error": "not_found"], keepAlive: false)
            }
        }
    }

    private struct ModalButtonMatch {
        let button: XCUIElement
        let bundleId: String
        let containerType: String
        let label: String
    }

    private func findModalButton(
        bundleId: String,
        x: Double,
        y: Double,
        target: [String: Any]?
    ) -> ModalButtonMatch? {
        let pt = CGPoint(x: x, y: y)
        let wantLabel = (target?["label"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let wantId = (target?["identifier"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        var candidates: [String] = []
        if !bundleId.isEmpty {
            candidates.append(bundleId)
        }
        if !candidates.contains("com.apple.springboard") {
            candidates.append("com.apple.springboard")
        }

        let modalSpecs: [(String, XCUIElement.ElementType)] = [
            ("alert", .alert),
            ("sheet", .sheet),
            ("dialog", .dialog),
            ("popover", .popover),
        ]

        for bid in candidates {
            let app = cachedApp(bid)
            let state = app.state
            if bid != "com.apple.springboard" && state != .runningForeground && state != .runningBackground {
                continue
            }
            for (kindName, kindType) in modalSpecs {
                let modals = app.descendants(matching: kindType)
                if modals.count == 0 {
                    continue
                }
                let buttons = modals.descendants(matching: .button).allElementsBoundByIndex
                var geomFallback: ModalButtonMatch? = nil
                for btn in buttons {
                    guard btn.exists && btn.isEnabled else { continue }
                    let f = btn.frame
                    guard f.size.width.isFinite && f.size.height.isFinite && f.size.width > 1.0 && f.size.height > 1.0 else {
                        continue
                    }
                    let expanded = f.insetBy(dx: -6.0, dy: -6.0)
                    guard expanded.contains(pt) else { continue }
                    let bLabel = btn.label.trimmingCharacters(in: .whitespacesAndNewlines)
                    let bId = btn.identifier.trimmingCharacters(in: .whitespacesAndNewlines)
                    let match = ModalButtonMatch(button: btn, bundleId: bid, containerType: kindName, label: bLabel)
                    if !wantId.isEmpty && bId == wantId {
                        return match
                    }
                    if !wantLabel.isEmpty && bLabel == wantLabel {
                        return match
                    }
                    if geomFallback == nil {
                        geomFallback = match
                    }
                }
                if let fallback = geomFallback {
                    return fallback
                }
            }
        }
        return nil
    }

    private func screenCoordinate(x: Double, y: Double, bundleId: String = "") -> (XCUICoordinate, String, String) {
        // Always anchor non-modal screen coordinates on SpringBoard: externally launched apps
        // (simctl launch, including Compose Multiplatform / Skia MTKView apps) can drop taps
        // when XCUICoordinate is rooted on XCUIApplication(bundleIdentifier: appBundleId).
        let springboard = cachedApp("com.apple.springboard")
        let coord = springboard.coordinate(withNormalizedOffset: .zero).withOffset(CGVector(dx: x, dy: y))
        return (coord, "xcui_springboard_coordinate_tap", "com.apple.springboard")
    }

    private func captureSnapshot(bundleId: String, includeRemote: Bool, maxDepth: Int, extraBundles: [String] = [], budgetMs: Int = 2500) -> [String: Any] {
        let t0 = Date()
        let clampedBudgetMs = max(500, min(6000, budgetMs))
        let budgetSeconds: TimeInterval = Double(clampedBudgetMs) / 1000.0
        var roots: [[String: Any]] = []
        var probedBundles: [String] = []
        var diagnostics: [String: Any] = [:]
        var seenBundles = Set<String>()

        func containsModalElement(_ snap: XCUIElementSnapshot, depth: Int = 0) -> Bool {
            if depth > 8 { return false }
            let f = snap.frame
            let hasFrame = f.size.width.isFinite && f.size.height.isFinite && f.size.width > 1.0 && f.size.height > 1.0
            let elemType = snap.elementType
            if hasFrame && (elemType == .alert || elemType == .sheet || elemType == .dialog || elemType == .popover) {
                return true
            }
            for child in snap.children {
                if containsModalElement(child, depth: depth + 1) {
                    return true
                }
            }
            return false
        }

        func hasVisibleRemoteContent(_ snap: XCUIElementSnapshot, depth: Int = 0) -> Bool {
            if depth > 8 { return false }
            if depth > 0 {
                let f = snap.frame
                if f.size.width.isFinite && f.size.height.isFinite && f.size.width > 1.0 && f.size.height > 1.0 {
                    if !snap.label.isEmpty || !snap.title.isEmpty {
                        return true
                    }
                    switch snap.elementType {
                    case .alert, .sheet, .dialog, .popover, .button, .cell, .image,
                         .staticText, .textField, .searchField, .collectionView, .table,
                         .navigationBar, .toolbar:
                        return true
                    default:
                        break
                    }
                }
            }
            for child in snap.children {
                if hasVisibleRemoteContent(child, depth: depth + 1) {
                    return true
                }
            }
            return false
        }

        func snapshotBundle(_ bid: String, isRemote: Bool) {
            if bid.isEmpty || seenBundles.contains(bid) { return }
            if isRemote && Date().timeIntervalSince(t0) > budgetSeconds {
                diagnostics[bid] = ["skipped": "budget_exceeded"]
                return
            }
            seenBundles.insert(bid)
            let app = cachedApp(bid)
            // IMPORTANT: NEVER call app.activate() here — calling activate() cancels presented sheets/pickers!
            // Skip `.notRunning` (1) and `.runningBackgroundSuspended` (2): snapshotting suspended services
            // stalls XCTest for ~10s and starves live foreground remote sheets (e.g. DocumentManagerUICore.Service).
            let state = app.state
            if isRemote && state != .runningForeground && state != .runningBackground {
                diagnostics[bid] = ["state": state.rawValue, "skipped": "inactive_state"]
                return
            }
            if let snap = try? app.snapshot() {
                if isRemote && !hasVisibleRemoteContent(snap) {
                    diagnostics[bid] = ["state": state.rawValue, "skipped": "no_visible_content"]
                    return
                }
                var total = 0
                var serialized = serializeSnapshot(snap, ownerBundle: bid, depth: 0, maxDepth: maxDepth, isRemote: isRemote, nodeCount: &total)
                serialized["owner_app"] = bid
                serialized["is_remote_host"] = isRemote
                diagnostics[bid] = ["state": state.rawValue, "nodes": total]
                let children = (serialized["children"] as? [[String: Any]]) ?? []
                if !children.isEmpty || !isRemote {
                    roots.append(serialized)
                    probedBundles.append(bid)
                }
            } else {
                diagnostics[bid] = ["state": state.rawValue, "nodes": 0]
            }
        }

        if !bundleId.isEmpty {
            snapshotBundle(bundleId, isRemote: false)
        }
        if includeRemote {
            // Probe live launchctl-discovered remote UI services (extraBundles) FIRST,
            // then known high-priority foreground sheet/picker/share/camera hosts and SpringBoard modals.
            let ordered: [String]
            if extraBundles.isEmpty {
                ordered = Self.defaultOrderedRemoteHosts
            } else {
                let priorityHosts = Self.priorityRemoteHosts
                let rawCandidates = extraBundles + priorityHosts + Self.remoteSystemBundles
                var merged: [String] = []
                merged.reserveCapacity(rawCandidates.count)
                var seenCand = Set<String>()
                for c in rawCandidates {
                    if !c.isEmpty && seenCand.insert(c).inserted {
                        merged.append(c)
                    }
                }
                ordered = merged
            }
            for host in ordered.prefix(20) {
                if Date().timeIntervalSince(t0) > budgetSeconds {
                    diagnostics[host] = ["skipped": "budget_exceeded"]
                    continue
                }
                if host == "com.apple.springboard" {
                    let app = cachedApp(host)
                    if let snap = try? app.snapshot() {
                        let sbState = app.state.rawValue
                        let hasModal = containsModalElement(snap)
                        if hasModal {
                            var total = 0
                            var serialized = serializeSnapshot(snap, ownerBundle: host, depth: 0, maxDepth: maxDepth, isRemote: true, nodeCount: &total)
                            serialized["owner_app"] = host
                            serialized["is_remote_host"] = true
                            roots.append(serialized)
                            probedBundles.append(host)
                            diagnostics[host] = ["state": sbState, "nodes": total, "modal": true]
                        } else {
                            diagnostics[host] = ["state": sbState, "modal": false]
                        }
                    }
                } else {
                    snapshotBundle(host, isRemote: true)
                }
            }
        }

        let elapsedMs = round(Date().timeIntervalSince(t0) * 1000.0 * 100.0) / 100.0
        let screenFrame = resolveViewport(from: roots)
        return [
            "ok": true,
            "engine": "ios_xctest",
            "extract_ms": elapsedMs,
            "probed_bundles": probedBundles,
            "probed_diagnostics": diagnostics,
            "viewport": ["width": Int(round(screenFrame.width)), "height": Int(round(screenFrame.height))],
            "roots": roots,
        ]
    }

    private func resolveViewport(from roots: [[String: Any]]) -> CGSize {
        func frameSize(of dict: [String: Any], requireOriginZero: Bool) -> CGSize? {
            guard let f = dict["frame"] as? [String: Any],
                  let x = f["x"] as? Double,
                  let y = f["y"] as? Double,
                  let w = f["width"] as? Double,
                  let h = f["height"] as? Double,
                  x.isFinite, y.isFinite, w.isFinite, h.isFinite,
                  w > 0, h > 0 else {
                return nil
            }
            if requireOriginZero && (abs(x) > 1.0 || abs(y) > 1.0) {
                return nil
            }
            return CGSize(width: w, height: h)
        }

        // 1. Prefer the target (non-remote) application root or Window frame anchored at (0, 0),
        //    which is always in the exact point coordinate space of XCUIElementSnapshot frames.
        for root in roots where (root["is_remote_host"] as? Bool) != true {
            if let sz = frameSize(of: root, requireOriginZero: true) {
                return sz
            }
            if let kids = root["children"] as? [[String: Any]] {
                for child in kids where (child["role"] as? String) == "Window" {
                    if let sz = frameSize(of: child, requireOriginZero: true) {
                        return sz
                    }
                }
            }
        }

        // 2. Next, any full-screen root anchored at (0, 0) (largest area wins).
        var bestFull: CGSize?
        for root in roots {
            if let sz = frameSize(of: root, requireOriginZero: true) {
                if bestFull == nil || (sz.width * sz.height) > (bestFull!.width * bestFull!.height) {
                    bestFull = sz
                }
            }
        }
        if let bestFull = bestFull {
            return bestFull
        }

        // 3. Query SpringBoard's frame directly (same coordinate system as screenCoordinate(x:y:))
        //    so XCTRunner's legacy 320x480 UIScreen.main.bounds never leaks into viewport.
        let sbFrame = XCUIApplication(bundleIdentifier: "com.apple.springboard").frame
        if sbFrame.size.width.isFinite && sbFrame.size.height.isFinite
            && sbFrame.size.width > 0 && sbFrame.size.height > 0 {
            return sbFrame.size
        }

        // 4. Fallback to bounding extent of roots or UIScreen.main.bounds.
        var maxW = UIScreen.main.bounds.size.width
        var maxH = UIScreen.main.bounds.size.height
        for root in roots {
            if let f = root["frame"] as? [String: Any],
               let x = f["x"] as? Double, let y = f["y"] as? Double,
               let w = f["width"] as? Double, let h = f["height"] as? Double,
               x.isFinite, y.isFinite, w.isFinite, h.isFinite, w > 0, h > 0 {
                maxW = max(maxW, CGFloat(x + w))
                maxH = max(maxH, CGFloat(y + h))
            }
        }
        return CGSize(width: maxW, height: maxH)
    }

    private func serializeSnapshot(
        _ snap: XCUIElementSnapshot,
        ownerBundle: String,
        depth: Int,
        maxDepth: Int,
        isRemote: Bool,
        nodeCount: inout Int
    ) -> [String: Any] {
        nodeCount += 1
        let f = snap.frame
        let elemType = snap.elementType
        let roleName = Self.elementTypeName(elemType)
        let isSecure = elemType == .secureTextField
        var out = Dictionary<String, Any>(minimumCapacity: 13)
        out["role"] = roleName
        out["type"] = roleName
        out["owner_app"] = ownerBundle
        out["enabled"] = snap.isEnabled
        out["selected"] = snap.isSelected
        out["is_remote"] = isRemote
        out["frame"] = [
            "x": f.origin.x.isFinite ? f.origin.x : 0.0,
            "y": f.origin.y.isFinite ? f.origin.y : 0.0,
            "width": f.size.width.isFinite ? f.size.width : 0.0,
            "height": f.size.height.isFinite ? f.size.height : 0.0,
        ]
        if !isSecure {
            let label = snap.label
            if !label.isEmpty { out["AXLabel"] = label }
            let title = snap.title
            if !title.isEmpty { out["title"] = title }
            let identifier = snap.identifier
            if !identifier.isEmpty { out["AXUniqueId"] = identifier }
            if let placeholder = snap.placeholderValue, !placeholder.isEmpty {
                out["placeholder"] = placeholder
            }
            if let val = snap.value {
                if let s = val as? String, !s.isEmpty {
                    out["AXValue"] = s
                } else if let n = val as? NSNumber {
                    out["AXValue"] = n
                }
            }
        }
        if depth < maxDepth && !isSecure {
            let kids = snap.children
            if !kids.isEmpty {
                var serializedKids: [[String: Any]] = []
                serializedKids.reserveCapacity(kids.count)
                for kid in kids {
                    serializedKids.append(
                        serializeSnapshot(kid, ownerBundle: ownerBundle, depth: depth + 1, maxDepth: maxDepth, isRemote: isRemote, nodeCount: &nodeCount)
                    )
                }
                out["children"] = serializedKids
            }
        }
        return out
    }

    private static func elementTypeName(_ t: XCUIElement.ElementType) -> String {
        switch t {
        case .application: return "Application"
        case .window: return "Window"
        case .sheet: return "Sheet"
        case .drawer: return "Drawer"
        case .alert: return "Alert"
        case .dialog: return "Dialog"
        case .button: return "Button"
        case .radioButton: return "RadioButton"
        case .checkBox: return "CheckBox"
        case .disclosureTriangle: return "DisclosureTriangle"
        case .popUpButton: return "PopUpButton"
        case .comboBox: return "ComboBox"
        case .menuButton: return "MenuButton"
        case .toolbarButton: return "ToolbarButton"
        case .popover: return "Popover"
        case .keyboard: return "Keyboard"
        case .key: return "Key"
        case .navigationBar: return "NavigationBar"
        case .tabBar: return "TabBar"
        case .tabGroup: return "TabGroup"
        case .toolbar: return "Toolbar"
        case .statusBar: return "StatusBar"
        case .table: return "Table"
        case .tableRow: return "TableRow"
        case .tableColumn: return "TableColumn"
        case .outline: return "Outline"
        case .outlineRow: return "OutlineRow"
        case .browser: return "Browser"
        case .collectionView: return "CollectionView"
        case .slider: return "Slider"
        case .pageIndicator: return "PageIndicator"
        case .progressIndicator: return "ProgressIndicator"
        case .activityIndicator: return "ActivityIndicator"
        case .segmentedControl: return "SegmentedControl"
        case .picker: return "Picker"
        case .pickerWheel: return "PickerWheel"
        case .switch: return "Switch"
        case .toggle: return "Toggle"
        case .link: return "Link"
        case .image: return "Image"
        case .icon: return "Icon"
        case .searchField: return "SearchField"
        case .scrollView: return "ScrollView"
        case .scrollBar: return "ScrollBar"
        case .staticText: return "StaticText"
        case .textField: return "TextField"
        case .secureTextField: return "SecureTextField"
        case .datePicker: return "DatePicker"
        case .textView: return "TextView"
        case .menu: return "Menu"
        case .menuItem: return "MenuItem"
        case .menuBar: return "MenuBar"
        case .menuBarItem: return "MenuBarItem"
        case .cell: return "Cell"
        case .tab: return "Tab"
        case .webView: return "WebView"
        case .group: return "Group"
        case .other: return "Other"
        default: return "Other"
        }
    }
}
