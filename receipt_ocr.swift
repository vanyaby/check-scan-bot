import Foundation
import Vision
import CoreImage

let feeAmountPattern = #"(?i)^(?:[0-9][0-9 .,]*|[oо])\s*(?:₽|[рpr]\.?|руб\.?|RUB|RUR)$"#

// A short dash or a small “0 ₽” may be omitted or misread by whole-page OCR.
func feeCell(data: Data, roi: CGRect, label: CGRect, stacked: Bool = false) throws -> String? {
    guard let page = CIImage(data: data, options: [.applyOrientationProperty: true]) else { return nil }
    let extent = page.extent
    let table = VNImageRectForNormalizedRect(roi, Int(extent.width), Int(extent.height))
    let region = stacked
        ? CGRect(x: max(0, label.minX - 0.015), y: label.midY - label.height * 2.65,
                 width: 0.38, height: label.height * 1.95)
        : CGRect(x: 0.52, y: label.midY - label.height * 0.76, width: 0.47, height: label.height * 1.52)
    let band = CGRect(x: table.minX + table.width * region.minX,
                      y: table.minY + region.minY * table.height,
                      width: table.width * region.width, height: region.height * table.height)
        .integral.intersection(extent)
    guard band.width > 8, band.height > 3 else { return nil }
    let cell = page.cropped(to: band).transformed(by: CGAffineTransform(translationX: -band.minX, y: -band.minY))
    let context = CIContext()
    let width = Int(band.width), height = Int(band.height)
    var pixels = [UInt8](repeating: 255, count: width * height)
    context.render(cell, toBitmap: &pixels, rowBytes: width, bounds: cell.extent,
                   format: .L8, colorSpace: CGColorSpaceCreateDeviceGray())
    var left = width, right = -1, bottom = height, top = -1, ink = 0
    for y in 0..<height {
        for x in 0..<width where pixels[y * width + x] < 150 {
            left = min(left, x); right = max(right, x)
            bottom = min(bottom, y); top = max(top, y); ink += 1
        }
    }
    guard ink > 0 else { return nil }
    let w = right - left + 1, h = top - bottom + 1
    let font = label.height * table.height
    if !stacked && left > width / 2 && right < width - 1 && bottom > 0 && top < height - 1 &&
        abs(Double(bottom + top + 1 - height)) <= Double(height) * 0.35 &&
        Double(w) >= font * 0.45 && Double(w) <= font * 2.2 &&
        w >= 4 * h {
        // A thin dash in a JPEG may cover one main row and spill into a second.
        let strongStroke = h == 2 && (bottom...top).contains { y in
            let start = y * width + left
            let rowInk = pixels[start..<(start + w)].filter { $0 < 150 }.count
            return rowInk * 5 >= w * 4
        }
        if ink >= w * h * 2 / 3 || strongStroke {
            return "—"
        }
    }
    // Zoom only the occupied pixels, leaving room around the glyphs.
    let glyphs = CGRect(x: left, y: 0, width: w, height: height).insetBy(dx: -4, dy: 0)
        .intersection(cell.extent)
    let scale = min(5.0, max(1.0, 60 / Double(height)))
    let enlarged = cell.cropped(to: glyphs).transformed(by: CGAffineTransform(scaleX: scale, y: scale))
    guard let cg = context.createCGImage(enlarged, from: enlarged.extent) else { return nil }
    let detail = VNRecognizeTextRequest()
    detail.recognitionLevel = .accurate
    detail.recognitionLanguages = ["ru-RU", "en-US"]
    detail.usesLanguageCorrection = false
    detail.minimumTextHeight = 0.005
    try VNImageRequestHandler(cgImage: cg).perform([detail])
    let text = (detail.results ?? []).sorted { $0.boundingBox.minX < $1.boundingBox.minX }
        .compactMap { $0.topCandidates(1).first?.string }.joined(separator: " ")
    return text.range(of: feeAmountPattern, options: .regularExpression) == nil ? nil : text
}

func sberBody(_ data: Data, grayscale: Bool) throws -> [[String]] {
    guard let page = CIImage(data: data, options: [.applyOrientationProperty: true]),
          page.extent.width < page.extent.height * 0.66 else { return [] }
    let bounds = page.extent
    let region = CGRect(x: bounds.minX, y: bounds.minY + bounds.height * 0.22,
                        width: bounds.width * 0.62, height: bounds.height * 0.39).integral
    let crop = page.cropped(to: region)
    let source = grayscale
        ? crop.applyingFilter("CIColorControls", parameters: [kCIInputSaturationKey: 0.0])
        : crop
    let zoom = min(4.0, 900 / region.width)
    let detail = source.applyingFilter("CILanczosScaleTransform", parameters: [kCIInputScaleKey: zoom])
        .applyingFilter("CIUnsharpMask", parameters: [kCIInputRadiusKey: 2, kCIInputIntensityKey: grayscale ? 1.6 : 0.8])
    let variants = [false, true].map { correction -> VNRecognizeTextRequest in
        let variant = VNRecognizeTextRequest()
        variant.recognitionLevel = .accurate
        variant.recognitionLanguages = ["ru-RU"]
        variant.usesLanguageCorrection = correction
        variant.minimumTextHeight = 0.004
        variant.customWords = ["Сумма перевода", "Комиссия", "Счёт отправителя", "Номер документа"]
        return variant
    }
    let context = CIContext()
    guard let image = context.createCGImage(detail, from: detail.extent) else { return [] }
    try VNImageRequestHandler(cgImage: image).perform(variants)
    return variants.map { variant in
        (variant.results ?? []).sorted { $0.boundingBox.midY > $1.boundingBox.midY }
            .compactMap { $0.topCandidates(1).first?.string.trimmingCharacters(in: .whitespaces) }
    }
}

// Image bytes come through stdin so banking screenshots never need a temporary file.
let request = VNRecognizeTextRequest()
let retrySber = CommandLine.arguments.contains("--sber-retry")
request.recognitionLevel = .accurate
request.minimumTextHeight = 0.005
request.recognitionLanguages = ["ru-RU", "en-US"]
request.usesLanguageCorrection = retrySber
let bytes = FileHandle.standardInput.readDataToEndOfFile()
do {
    let grayscaleBody = CommandLine.arguments.contains("--sber-body-gray")
    if grayscaleBody || CommandLine.arguments.contains("--sber-body") {
        let body = try sberBody(bytes, grayscale: grayscaleBody)
        FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: body))
        exit(0)
    }
    let handler: VNImageRequestHandler
    if retrySber, let source = CIImage(data: bytes, options: [.applyOrientationProperty: true]) {
        let scale = max(1.0, min(2.0, 2050 / max(source.extent.width, source.extent.height)))
        let image = source.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        handler = VNImageRequestHandler(ciImage: image, options: [:])
    } else {
        handler = VNImageRequestHandler(data: bytes, options: [:])
    }
    let rectangles = VNDetectRectanglesRequest()
    rectangles.minimumConfidence = 0.75
    rectangles.minimumAspectRatio = 0.25
    rectangles.maximumObservations = 10
    try handler.perform([rectangles])
    // A screenshot of a conversation may contain a receipt against a chat background.
    var largestArea = 0.18
    for rectangle in rectangles.results ?? [] {
        let bounds = rectangle.boundingBox
        let area = bounds.width * bounds.height
        if bounds.height > 0.45 && area > largestArea {
            request.regionOfInterest = bounds
            largestArea = area
        }
    }
    try handler.perform([request])
    let observations = request.results ?? []
    var boxes: [[String: Any]] = observations.compactMap { observation in
        guard let candidate = observation.topCandidates(1).first else { return nil }
        let rect = observation.boundingBox
        return ["text": candidate.string, "x": rect.minX, "y": rect.midY, "h": rect.height]
    }
    let fees = observations.filter {
        $0.topCandidates(1).first?.string.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: ": ")) == "комиссия"
    }
    if fees.count == 1 {
        let label = fees[0].boundingBox
        let isSberReceipt = boxes.prefix(6).contains { ($0["text"] as? String)?.lowercased() == "чек по операции" } &&
            boxes.prefix(6).contains { ($0["text"] as? String)?.range(of: #"(?i)сбер\s*банк$"#, options: .regularExpression) != nil }
        let stackedCell = boxes.indices.filter { index in
            guard let x = boxes[index]["x"] as? CGFloat, let y = boxes[index]["y"] as? CGFloat else { return false }
            return abs(x - label.minX) <= 0.045 && y < label.midY - label.height * 0.7 &&
                y > label.midY - label.height * 2.65
        }
        let occupied = observations.contains {
            $0.boundingBox.minX > 0.45 && abs($0.boundingBox.midY - label.midY) < label.height * 0.7
        }
        if isSberReceipt && !occupied, stackedCell.count == 1,
           let index = stackedCell.first, let text = boxes[index]["text"] as? String,
           text.range(of: #"^\d[\d .,]*=$"#, options: .regularExpression) != nil,
           let value = try? feeCell(data: bytes, roi: request.regionOfInterest, label: label, stacked: true) {
            boxes[index]["text"] = value
        } else if label.minX < 0.35 && !occupied,
           let value = try? feeCell(data: bytes, roi: request.regionOfInterest, label: label) {
            boxes.append(["text": value, "x": 0.8, "y": label.midY, "h": label.height])
        }
    }
    FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: boxes))
} catch {
    FileHandle.standardError.write(Data("Не удалось прочитать изображение.\n".utf8))
    exit(1)
}
