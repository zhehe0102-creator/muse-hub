import AppKit
import CoreGraphics
import Foundation

// 生成符合 Apple macOS (Big Sur / Sequoia) 人机界面规范的 1024x1024 Muse Hub 专属应用图标
// 规范：1024x1024 透明画布，居中 824x824 连续曲率圆角矩形（Squircle），柔和投影 + 极光玻璃底板 + 立体 M 枢纽徽标 + AI 四芒星

func makeContinuousRoundedRect(in rect: CGRect, radius: CGFloat) -> CGPath {
    // 使用 Apple AppKit 的 NSBezierPath 近似连续曲率超椭圆
    let path = CGMutablePath()
    let x = rect.minX, y = rect.minY, w = rect.width, h = rect.height
    let r = min(radius, min(w, h) / 2.0)
    let k: CGFloat = 1.18 // 柔化角落曲线使其接近 macOS Squircle 连续曲率
    let c = r * 0.55228475 * k

    path.move(to: CGPoint(x: x + r, y: y))
    path.addLine(to: CGPoint(x: x + w - r, y: y))
    path.addCurve(to: CGPoint(x: x + w, y: y + r),
                  control1: CGPoint(x: x + w - r + c, y: y),
                  control2: CGPoint(x: x + w, y: y + r - c))
    path.addLine(to: CGPoint(x: x + w, y: y + h - r))
    path.addCurve(to: CGPoint(x: x + w - r, y: y + h),
                  control1: CGPoint(x: x + w, y: y + h - r + c),
                  control2: CGPoint(x: x + w - r + c, y: y + h))
    path.addLine(to: CGPoint(x: x + r, y: y + h))
    path.addCurve(to: CGPoint(x: x, y: y + h - r),
                  control1: CGPoint(x: x + r - c, y: y + h),
                  control2: CGPoint(x: x, y: y + h - r + c))
    path.addLine(to: CGPoint(x: x, y: y + r))
    path.addCurve(to: CGPoint(x: x + r, y: y),
                  control1: CGPoint(x: x, y: y + r - c),
                  control2: CGPoint(x: x + r - c, y: y))
    path.closeSubpath()
    return path
}

func drawSparkle(ctx: CGContext, center: CGPoint, outerR: CGFloat, innerR: CGFloat) {
    let p = CGMutablePath()
    let pts = 4
    for i in 0..<(pts * 2) {
        let angle = CGFloat(i) * .pi / CGFloat(pts) - .pi / 2.0
        let r = (i % 2 == 0) ? outerR : innerR
        let pt = CGPoint(x: center.x + cos(angle) * r, y: center.y + sin(angle) * r)
        if i == 0 { p.move(to: pt) } else { p.addLine(to: pt) }
    }
    p.closeSubpath()
    ctx.addPath(p)
}

func renderMasterIcon(size: Int = 1024) -> NSBitmapImageRep {
    let s = CGFloat(size)
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: size,
        pixelsHigh: size,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    )!
    rep.size = NSSize(width: s, height: s)

    NSGraphicsContext.saveGraphicsState()
    let nsCtx = NSGraphicsContext(bitmapImageRep: rep)!
    NSGraphicsContext.current = nsCtx
    let ctx = nsCtx.cgContext
    ctx.setAllowsAntialiasing(true)
    ctx.setShouldAntialias(true)
    ctx.interpolationQuality = .high

    let cs = CGColorSpaceCreateDeviceRGB()

    // 1. Apple 标准 Squircle 图标主体区域（824x824 居中，留足 100px 投影安全边）
    let inset = s * (100.0 / 1024.0)
    let bodyRect = CGRect(x: inset, y: inset, width: s - inset * 2, height: s - inset * 2)
    let cornerR = bodyRect.width * 0.225
    let squircle = makeContinuousRoundedRect(in: bodyRect, radius: cornerR)

    // 柔和外部底座阴影
    ctx.saveGState()
    ctx.setShadow(offset: CGSize(width: 0, height: -s * 0.018), blur: s * 0.036,
                  color: CGColor(colorSpace: cs, components: [0.02, 0.04, 0.14, 0.42])!)
    ctx.addPath(squircle)
    ctx.setFillColor(CGColor(colorSpace: cs, components: [0.07, 0.10, 0.28, 1.0])!)
    ctx.fillPath()
    ctx.restoreGState()

    // 2. 裁剪到 Squircle 内绘制高级极光玻璃底板
    ctx.saveGState()
    ctx.addPath(squircle)
    ctx.clip()

    // 主对角渐变：深海夜蓝 -> 皇家靛紫 -> 极光青蓝
    let bgColors = [
        CGColor(colorSpace: cs, components: [0.055, 0.086, 0.235, 1.0])!, // #0E163C 左下深邃
        CGColor(colorSpace: cs, components: [0.184, 0.196, 0.596, 1.0])!, // #2F3298 中部靛紫
        CGColor(colorSpace: cs, components: [0.078, 0.455, 0.722, 1.0])!, // #1474B8 右上过渡
        CGColor(colorSpace: cs, components: [0.039, 0.686, 0.718, 1.0])!, // #0AAFB7 右上极光青
    ] as CFArray
    let bgGrad = CGGradient(colorsSpace: cs, colors: bgColors, locations: [0.0, 0.42, 0.76, 1.0])!
    ctx.drawLinearGradient(
        bgGrad,
        start: CGPoint(x: bodyRect.minX, y: bodyRect.minY),
        end: CGPoint(x: bodyRect.maxX, y: bodyRect.maxY),
        options: [.drawsBeforeStartLocation, .drawsAfterEndLocation]
    )

    // 顶部柔和极光光晕（青蓝高光）
    let glowTop = CGGradient(
        colorsSpace: cs,
        colors: [
            CGColor(colorSpace: cs, components: [0.22, 0.90, 0.96, 0.48])!,
            CGColor(colorSpace: cs, components: [0.22, 0.90, 0.96, 0.0])!,
        ] as CFArray,
        locations: [0.0, 1.0]
    )!
    ctx.drawRadialGradient(
        glowTop,
        startCenter: CGPoint(x: bodyRect.maxX - bodyRect.width * 0.18, y: bodyRect.maxY - bodyRect.height * 0.12),
        startRadius: 0,
        endCenter: CGPoint(x: bodyRect.maxX - bodyRect.width * 0.18, y: bodyRect.maxY - bodyRect.height * 0.12),
        endRadius: bodyRect.width * 0.65,
        options: []
    )

    // 左下紫罗兰氛围光
    let glowBot = CGGradient(
        colorsSpace: cs,
        colors: [
            CGColor(colorSpace: cs, components: [0.58, 0.30, 0.96, 0.36])!,
            CGColor(colorSpace: cs, components: [0.58, 0.30, 0.96, 0.0])!,
        ] as CFArray,
        locations: [0.0, 1.0]
    )!
    ctx.drawRadialGradient(
        glowBot,
        startCenter: CGPoint(x: bodyRect.minX + bodyRect.width * 0.18, y: bodyRect.minY + bodyRect.height * 0.22),
        startRadius: 0,
        endCenter: CGPoint(x: bodyRect.minX + bodyRect.width * 0.18, y: bodyRect.minY + bodyRect.height * 0.22),
        endRadius: bodyRect.width * 0.55,
        options: []
    )

    // 背景微妙的枢纽轨道环（体现 Multi-Account Hub 中心概念）
    ctx.saveGState()
    ctx.setStrokeColor(CGColor(colorSpace: cs, components: [1.0, 1.0, 1.0, 0.10])!)
    ctx.setLineWidth(s * 0.004)
    let cx = s * 0.5, cy = s * 0.5
    ctx.addEllipse(in: CGRect(x: cx - s * 0.31, y: cy - s * 0.31, width: s * 0.62, height: s * 0.62))
    ctx.strokePath()
    ctx.setStrokeColor(CGColor(colorSpace: cs, components: [1.0, 1.0, 1.0, 0.06])!)
    ctx.addEllipse(in: CGRect(x: cx - s * 0.22, y: cy - s * 0.22, width: s * 0.44, height: s * 0.44))
    ctx.strokePath()
    ctx.restoreGState()

    // 3. 中心磨砂玻璃徽章底盘
    let badgeRect = CGRect(x: cx - s * 0.285, y: cy - s * 0.285, width: s * 0.57, height: s * 0.57)
    let badgePath = makeContinuousRoundedRect(in: badgeRect, radius: badgeRect.width * 0.26)
    ctx.saveGState()
    ctx.addPath(badgePath)
    ctx.setFillColor(CGColor(colorSpace: cs, components: [1.0, 1.0, 1.0, 0.10])!)
    ctx.fillPath()
    ctx.addPath(badgePath)
    ctx.setStrokeColor(CGColor(colorSpace: cs, components: [1.0, 1.0, 1.0, 0.24])!)
    ctx.setLineWidth(s * 0.0045)
    ctx.strokePath()
    ctx.restoreGState()

    // 4. 主图形：立体发光「M」枢纽折带（带柔和投影 + 冰白-淡青金属质感渐变）
    let mLeftX = cx - s * 0.175
    let mRightX = cx + s * 0.175
    let mBotY = cy - s * 0.145
    let mTopY = cy + s * 0.145
    let mMidY = cy - s * 0.015
    let strokeW = s * 0.064

    let mPath = CGMutablePath()
    mPath.move(to: CGPoint(x: mLeftX, y: mBotY))
    mPath.addLine(to: CGPoint(x: mLeftX, y: mTopY))
    mPath.addLine(to: CGPoint(x: cx, y: mMidY))
    mPath.addLine(to: CGPoint(x: mRightX, y: mTopY))
    mPath.addLine(to: CGPoint(x: mRightX, y: mBotY))

    let strokedM = mPath.copy(strokingWithWidth: strokeW, lineCap: .round, lineJoin: .round, miterLimit: 4.0)

    // M 投影
    ctx.saveGState()
    ctx.setShadow(offset: CGSize(width: 0, height: -s * 0.014), blur: s * 0.028,
                  color: CGColor(colorSpace: cs, components: [0.02, 0.05, 0.20, 0.52])!)
    ctx.addPath(strokedM)
    ctx.setFillColor(CGColor(colorSpace: cs, components: [1.0, 1.0, 1.0, 1.0])!)
    ctx.fillPath()
    ctx.restoreGState()

    // M 渐变填充
    ctx.saveGState()
    ctx.addPath(strokedM)
    ctx.clip()
    let mGrad = CGGradient(
        colorsSpace: cs,
        colors: [
            CGColor(colorSpace: cs, components: [1.0, 1.0, 1.0, 1.0])!,
            CGColor(colorSpace: cs, components: [0.89, 0.96, 1.0, 1.0])!,
            CGColor(colorSpace: cs, components: [0.76, 0.91, 0.99, 1.0])!,
        ] as CFArray,
        locations: [0.0, 0.55, 1.0]
    )!
    ctx.drawLinearGradient(
        mGrad,
        start: CGPoint(x: cx, y: mTopY + strokeW),
        end: CGPoint(x: cx, y: mBotY - strokeW),
        options: [.drawsBeforeStartLocation, .drawsAfterEndLocation]
    )
    ctx.restoreGState()

    // 5. 下方中心发光枢纽节点（青金能量核，呼应 Muse 多账号池核心）
    let hubCenter = CGPoint(x: cx, y: mBotY - s * 0.018)
    let hubR = s * 0.038
    ctx.saveGState()
    ctx.setShadow(offset: .zero, blur: s * 0.032,
                  color: CGColor(colorSpace: cs, components: [0.22, 0.95, 0.90, 0.85])!)
    ctx.addEllipse(in: CGRect(x: hubCenter.x - hubR, y: hubCenter.y - hubR, width: hubR * 2, height: hubR * 2))
    ctx.setFillColor(CGColor(colorSpace: cs, components: [0.36, 0.96, 0.92, 1.0])!)
    ctx.fillPath()
    ctx.restoreGState()

    // 节点高光核心
    let innerHubR = s * 0.017
    ctx.addEllipse(in: CGRect(x: hubCenter.x - innerHubR, y: hubCenter.y - innerHubR, width: innerHubR * 2, height: innerHubR * 2))
    ctx.setFillColor(CGColor(colorSpace: cs, components: [1.0, 1.0, 1.0, 0.95])!)
    ctx.fillPath()

    // 6. 右上角灵动 AI 四芒星（代表 Muse 创意灵感与多模态 AI）
    let starCenter = CGPoint(x: bodyRect.maxX - bodyRect.width * 0.19, y: bodyRect.maxY - bodyRect.height * 0.19)
    ctx.saveGState()
    ctx.setShadow(offset: .zero, blur: s * 0.025,
                  color: CGColor(colorSpace: cs, components: [0.70, 0.98, 1.0, 0.90])!)
    drawSparkle(ctx: ctx, center: starCenter, outerR: s * 0.056, innerR: s * 0.017)
    ctx.setFillColor(CGColor(colorSpace: cs, components: [1.0, 1.0, 1.0, 0.98])!)
    ctx.fillPath()
    ctx.restoreGState()

    // 小辅助星点
    let miniStar = CGPoint(x: starCenter.x - s * 0.070, y: starCenter.y + s * 0.045)
    drawSparkle(ctx: ctx, center: miniStar, outerR: s * 0.024, innerR: s * 0.008)
    ctx.setFillColor(CGColor(colorSpace: cs, components: [0.75, 0.98, 1.0, 0.88])!)
    ctx.fillPath()

    // 7. Apple 风格玻璃内描边高光（顶部亮、底部微光）
    ctx.addPath(squircle)
    ctx.setStrokeColor(CGColor(colorSpace: cs, components: [1.0, 1.0, 1.0, 0.28])!)
    ctx.setLineWidth(s * 0.006)
    ctx.strokePath()

    ctx.restoreGState()
    NSGraphicsContext.restoreGraphicsState()
    return rep
}

func savePNG(_ rep: NSBitmapImageRep, to path: String) throws {
    guard let data = rep.representation(using: .png, properties: [:]) else {
        throw NSError(domain: "IconGen", code: 1, userInfo: [NSLocalizedDescriptionKey: "PNG 编码失败"])
    }
    try data.write(to: URL(fileURLWithPath: path))
}

func resize(_ master: NSBitmapImageRep, px: Int) -> NSBitmapImageRep {
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: px,
        pixelsHigh: px,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    )!
    rep.size = NSSize(width: px, height: px)
    NSGraphicsContext.saveGraphicsState()
    let nsCtx = NSGraphicsContext(bitmapImageRep: rep)!
    NSGraphicsContext.current = nsCtx
    nsCtx.imageInterpolation = .high
    master.draw(in: NSRect(x: 0, y: 0, width: px, height: px))
    NSGraphicsContext.restoreGraphicsState()
    return rep
}

let args = CommandLine.arguments
guard args.count >= 2 else {
    fputs("Usage: generate_icon <output.iconset>\n", stderr)
    exit(1)
}
let iconsetDir = args[1]
let fm = FileManager.default
try? fm.removeItem(atPath: iconsetDir)
try fm.createDirectory(atPath: iconsetDir, withIntermediateDirectories: true)

let master = renderMasterIcon(size: 1024)
let specs: [(String, Int)] = [
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
]

for (name, px) in specs {
    let img = (px == 1024) ? master : resize(master, px: px)
    try savePNG(img, to: (iconsetDir as NSString).appendingPathComponent(name))
}
print("图标素材已生成: \(iconsetDir)")
