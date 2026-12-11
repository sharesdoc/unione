// 应用没有图标，系统通知与“访达”中显示空白。
// 构建时由 app/build.sh 调用：`swift app/IconGen.swift <输出.iconset 目录>`，
// 用 AppKit 绘制 UniOne 图标（蓝色渐变圆角方形 + 白色六边形网格符号，与菜单栏图标同款），
// 输出 iconutil 需要的各尺寸 PNG，再由 iconutil 打成 AppIcon.icns。不依赖任何外部图片文件。
import AppKit

/// 绘制一张边长为 px 像素的图标并写成 PNG。
/// - Parameters:
///   - px: 像素边长。
///   - url: 输出文件路径。
func render(_ px: Int, to url: URL) throws {
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: px, pixelsHigh: px, bitsPerSample: 8,
                               samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                               colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    let s = CGFloat(px)
    // macOS 图标网格：主体约占画布 80%，四周留白，圆角约为主体边长的 22.5%
    let inset = s * 0.1, side = s - inset * 2
    let body = NSRect(x: inset, y: inset, width: side, height: side)
    let path = NSBezierPath(roundedRect: body, xRadius: side * 0.225, yRadius: side * 0.225)
    NSGradient(starting: NSColor(calibratedRed: 0.20, green: 0.55, blue: 1.0, alpha: 1),
               ending: NSColor(calibratedRed: 0.04, green: 0.30, blue: 0.85, alpha: 1))!.draw(in: path, angle: -90)
    // 白色符号：与菜单栏同款 SF Symbol，居中，约占主体 58%
    let cfg = NSImage.SymbolConfiguration(pointSize: side * 0.5, weight: .semibold)
        .applying(NSImage.SymbolConfiguration(paletteColors: [.white]))
    if let sym = NSImage(systemSymbolName: "circle.hexagongrid.fill", accessibilityDescription: nil)?
        .withSymbolConfiguration(cfg) {
        let k = side * 0.58 / max(sym.size.width, sym.size.height)
        let w = sym.size.width * k, h = sym.size.height * k
        sym.draw(in: NSRect(x: (s - w) / 2, y: (s - h) / 2, width: w, height: h))
    }
    NSGraphicsContext.restoreGraphicsState()
    guard let png = rep.representation(using: .png, properties: [:]) else {
        throw NSError(domain: "IconGen", code: 1, userInfo: [NSLocalizedDescriptionKey: "PNG 编码失败"])
    }
    try png.write(to: url)
}

let args = CommandLine.arguments
guard args.count == 2 else { FileHandle.standardError.write("用法: swift IconGen.swift <输出.iconset>\n".data(using: .utf8)!); exit(2) }
let dir = URL(fileURLWithPath: args[1])
try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
// iconutil 要求的文件名与尺寸
for base in [16, 32, 128, 256, 512] {
    try render(base, to: dir.appendingPathComponent("icon_\(base)x\(base).png"))
    try render(base * 2, to: dir.appendingPathComponent("icon_\(base)x\(base)@2x.png"))
}
