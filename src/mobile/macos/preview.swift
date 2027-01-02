// The bridge supplies authorized PDF bytes, never a filename or URL.
import Foundation
import CoreGraphics
import ImageIO

func render() -> Bool {
    guard CommandLine.arguments.count == 2, let number = Int(CommandLine.arguments[1]),
          let provider = CGDataProvider(data: FileHandle.standardInput.readDataToEndOfFile() as CFData),
          let doc = CGPDFDocument(provider) else { return false }
    if doc.isEncrypted {
        FileHandle.standardOutput.write(Data("locked".utf8))
        return true
    }
    guard number > 0, number <= doc.numberOfPages, let page = doc.page(at: number) else { return false }
    let box = page.getBoxRect(.cropBox)
    guard box.width.isFinite, box.height.isFinite, box.width >= 1, box.height >= 1 else { return false }
    let scale = 1920 / max(box.width, box.height)
    let rotated = page.rotationAngle % 180 != 0
    let w = Int((rotated ? box.height : box.width) * scale)
    let h = Int((rotated ? box.width : box.height) * scale)
    guard w > 0, h > 0, let context = CGContext(data: nil, width: w, height: h,
        bitsPerComponent: 8, bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
        bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { return false }
    let rect = CGRect(x: 0, y: 0, width: w, height: h)
    context.setFillColor(gray: 1, alpha: 1)
    context.fill(rect)
    context.concatenate(page.getDrawingTransform(.cropBox, rect: rect, rotate: 0, preserveAspectRatio: true))
    context.drawPDFPage(page)
    let result = NSMutableData()
    guard let image = context.makeImage(),
          let dest = CGImageDestinationCreateWithData(result, "public.jpeg" as CFString, 1, nil) else { return false }
    CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: 0.91] as CFDictionary)
    guard CGImageDestinationFinalize(dest) else { return false }
    FileHandle.standardOutput.write(Data("\(doc.numberOfPages)\n".utf8))
    FileHandle.standardOutput.write(result as Data)
    return true
}

if !render() { exit(1) }
