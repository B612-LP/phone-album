// bash native/build.sh test — exercise the actual CLI across processes without
// writing the general clipboard, opening Finder, or changing sidebar favorites.
#import <AppKit/AppKit.h>
#import <ImageIO/ImageIO.h>
#import <zlib.h>

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "test failed at line %d: %s\n", __LINE__, #condition); exit(1); \
} } while (0)

static NSString *run(NSPasteboard *board, NSArray *arguments, int expectedStatus) {
    NSTask *task = [NSTask new];
    task.executableURL = [NSURL fileURLWithPath:@"build/album-helper"];
    task.arguments = arguments;
    task.environment = @{@"ALBUM_TEST_PASTEBOARD": board.name};
    NSPipe *output = [NSPipe pipe];
    task.standardOutput = output;
    if (expectedStatus == 2) task.standardError = NSFileHandle.fileHandleWithNullDevice;
    CHECK([task launchAndReturnError:NULL]);
    [task waitUntilExit];
    if (task.terminationStatus != expectedStatus)
        NSLog(@"%@ exited %d, expected %d", arguments, task.terminationStatus, expectedStatus);
    CHECK(task.terminationStatus == expectedStatus);
    NSData *data = output.fileHandleForReading.readDataToEndOfFile;
    return [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
}

static void fixture(NSString *path, NSString *type, size_t width, size_t height, int orientation) {
    CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGContextRef ctx = CGBitmapContextCreate(NULL, width, height, 8, 0, space,
                                            (CGBitmapInfo)kCGImageAlphaNoneSkipLast);
    CHECK(ctx);
    CGColorSpaceRelease(space);
    CGContextSetRGBFillColor(ctx, 0.3, 0.7, 0.4, 1);
    CGContextFillRect(ctx, CGRectMake(0, 0, width, height));
    if (!orientation) {
        CGContextSetRGBFillColor(ctx, 1, 0, 0, 1);
        CGContextFillRect(ctx, CGRectMake(0, height / 2, width / 2, height / 2));
        CGContextSetRGBFillColor(ctx, 0, 0, 1, 1);
        CGContextFillRect(ctx, CGRectMake(width / 2, 0, width / 2, height / 2));
    }
    CGImageRef image = CGBitmapContextCreateImage(ctx);
    CGContextRelease(ctx);
    CGImageDestinationRef dest = CGImageDestinationCreateWithURL(
        (__bridge CFURLRef)[NSURL fileURLWithPath:path], (__bridge CFStringRef)type, 1, NULL);
    CHECK(dest);
    NSDictionary *metadata = @{
        (id)kCGImagePropertyOrientation: @(orientation),
        (id)kCGImagePropertyGPSDictionary: @{
            (id)kCGImagePropertyGPSLatitude: @45, (id)kCGImagePropertyGPSLatitudeRef: @"N"
        }
    };
    CGImageDestinationAddImage(dest, image, orientation ? (__bridge CFDictionaryRef)metadata : NULL);
    CGImageRelease(image);
    CHECK(CGImageDestinationFinalize(dest));
    CFRelease(dest);
}

// A minimal RGB screenshot with non-default compression, so exact equality
// distinguishes the validated direct path from ImageIO re-encoding.
static void chunk(NSMutableData *png, const char *tag, NSData *payload) {
    uint32_t length = CFSwapInt32HostToBig((uint32_t)payload.length);
    [png appendBytes:&length length:4];
    NSUInteger start = png.length;
    [png appendBytes:tag length:4];
    [png appendData:payload];
    uint32_t crc = CFSwapInt32HostToBig((uint32_t)crc32(0, (const Bytef *)png.bytes + start,
                                                       (uInt)payload.length + 4));
    [png appendBytes:&crc length:4];
}

static NSMutableData *plainPNG(uint32_t width, uint32_t height, BOOL text, BOOL invalid) {
    NSMutableData *png = [NSMutableData dataWithBytes:"\x89PNG\r\n\x1a\n" length:8];
    uint8_t ihdr[13] = {0,0,0,0,0,0,0,0,8,2,0,0,0};
    OSWriteBigInt32(ihdr, 0, width);
    OSWriteBigInt32(ihdr, 4, height);
    chunk(png, "IHDR", [NSData dataWithBytes:ihdr length:13]);
    if (text) chunk(png, "tEXt", [NSData dataWithBytes:"Note\0private-value" length:18]);
    // The over-budget header case deliberately has no corresponding large payload.
    NSUInteger length = (uint64_t)width * height > (64ULL << 20) ? 1 : (width * 3 + 1) * height;
    NSData *pixels = [NSMutableData dataWithLength:length];
    uLongf n = compressBound(pixels.length);
    NSMutableData *payload = [NSMutableData dataWithLength:n];
    CHECK(compress2(payload.mutableBytes, &n, pixels.bytes, pixels.length, 1) == Z_OK);
    payload.length = n;
    if (invalid) ((uint8_t *)payload.mutableBytes)[0] = 0;
    // Android encoders may split the zlib stream across many IDAT chunks.
    NSUInteger split = n / 2;
    chunk(png, "IDAT", [payload subdataWithRange:NSMakeRange(0, split)]);
    chunk(png, "IDAT", [payload subdataWithRange:NSMakeRange(split, n - split)]);
    chunk(png, "IEND", NSData.data);
    return png;
}

static void verify(NSPasteboard *board, NSString *command, NSString *file, size_t width, size_t height) {
    NSString *count = @(board.changeCount).stringValue;
    run(board, @[command, file, count], 0);
    CHECK(board.changeCount != count.integerValue);
    CHECK(board.pasteboardItems.count == 1);
    CHECK([board.pasteboardItems.firstObject.types isEqualToArray:@[NSPasteboardTypePNG]]);
    CHECK([board canReadObjectForClasses:@[NSImage.class] options:nil]);
    NSData *bytes = [board dataForType:NSPasteboardTypePNG];
    CGImageSourceRef source = CGImageSourceCreateWithData((__bridge CFDataRef)bytes, NULL);
    CHECK(source && CFEqual(CGImageSourceGetType(source), CFSTR("public.png")));
    NSDictionary *metadata = CFBridgingRelease(CGImageSourceCopyPropertiesAtIndex(source, 0, NULL));
    CHECK([metadata[(id)kCGImagePropertyPixelWidth] unsignedLongValue] == width);
    CHECK([metadata[(id)kCGImagePropertyPixelHeight] unsignedLongValue] == height);
    CHECK(!metadata[(id)kCGImagePropertyGPSDictionary]);
    CFRelease(source);
}

static void verifyCamera(NSPasteboard *board, NSString *jpg) {
    fixture(jpg, @"public.jpeg", 2560, 1920, 0);
    // ImageIO may append an EXIF APP1 even when metadata was nil. Remove it
    // from our generated JPEG to mimic Bitmap.compress on Android.
    NSMutableData *jpeg = [NSMutableData dataWithContentsOfFile:jpg];
    for (size_t i = 2; i + 4 <= jpeg.length;) {
        const uint8_t *b = jpeg.bytes;
        if (b[i] != 0xff || (b[i + 1] & 0xf0) != 0xe0) break;
        size_t size = 2 + OSReadBigInt16(b, i + 2);
        CHECK(i + size <= jpeg.length);
        if (b[i + 1] == 0xe1) [jpeg replaceBytesInRange:NSMakeRange(i, size) withBytes:NULL length:0];
        else i += size;
    }
    CHECK([jpeg writeToFile:jpg atomically:YES]);
    verify(board, @"copy", jpg, 2560, 1920);
    NSData *png = [board dataForType:NSPasteboardTypePNG];
    CHECK(png.length > 2560 * 1920 * 3);  // the fast path uses stored DEFLATE
    CGImageSourceRef source = CGImageSourceCreateWithData((__bridge CFDataRef)png, NULL);
    CHECK(source);
    CGImageRef decoded = CGImageSourceCreateImageAtIndex(source, 0, NULL);
    CHECK(decoded);
    uint8_t pixels[16] = {0};
    CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGContextRef ctx = CGBitmapContextCreate(pixels, 2, 2, 8, 8, space,
        (CGBitmapInfo)kCGImageAlphaNoneSkipLast | kCGBitmapByteOrder32Big);
    CHECK(ctx);
    CGContextSetInterpolationQuality(ctx, kCGInterpolationNone);
    CGContextDrawImage(ctx, CGRectMake(0, 0, 2, 2), decoded);
    CHECK(pixels[0] > 235 && pixels[1] < 20 && pixels[2] < 20);   // red top left
    CHECK(pixels[4] < 100 && pixels[5] > 150 && pixels[6] < 130); // green top right
    CHECK(pixels[12] < 20 && pixels[13] < 20 && pixels[14] > 235); // blue bottom right
    CGContextRelease(ctx);
    CGColorSpaceRelease(space);
    CGImageRelease(decoded);
    CFRelease(source);
}

int main(void) {
    @autoreleasepool {
        NSPasteboard *board = NSPasteboard.pasteboardWithUniqueName;
        CHECK(board && ![board.name isEqualToString:NSPasteboardNameGeneral]);
        NSString *jpg = @"build/test photo.jpg", *heic = @"build/测试.heic", *png = @"build/test.png";
        fixture(jpg, @"public.jpeg", 160, 96, 6);
        fixture(heic, @"public.heic", 4096, 3072, 1);
        fixture(png, @"public.png", 16384, 128, 1);

        NSString *old = @(board.changeCount).stringValue;
        [board clearContents];
        CHECK([board setString:@"newer copy" forType:NSPasteboardTypeString]);
        NSString *current = @(board.changeCount).stringValue;
        CHECK([run(board, @[@"count"], 0) isEqualToString:[current stringByAppendingString:@"\n"]]);
        run(board, @[@"copy", jpg, old], 3);
        run(board, @[@"copy", jpg, @"not-a-count"], 2);
        run(board, @[@"copy", @"build/album-helper", current], 2);
        CHECK(board.changeCount == current.integerValue);
        CHECK([[board stringForType:NSPasteboardTypeString] isEqualToString:@"newer copy"]);
        NSString *marker = @"build/marker", *shot = @"build/shot-no-extension";
        CHECK([@"active" writeToFile:marker atomically:YES encoding:NSUTF8StringEncoding error:NULL]);
        run(board, @[@"copy", jpg, current, marker, @"old"], 3);
        run(board, @[@"screenshot", png, current, marker, @"act"], 3);
        run(board, @[@"screenshot", png, current, @"build/absent", @"active"], 3);
        run(board, @[@"screenshot", png, old, marker, @"active"], 3);
        NSMutableData *data = plainPNG(128, 16384, NO, NO);
        CHECK([data writeToFile:shot atomically:YES]);
        run(board, @[@"screenshot", shot, current, marker, @"active"], 0);
        CHECK([data isEqualToData:[board dataForType:NSPasteboardTypePNG]]);
        current = @(board.changeCount).stringValue;
        [data appendBytes:"junk" length:4];
        CHECK([data writeToFile:shot atomically:YES]);
        run(board, @[@"screenshot", shot, current], 2);
        data.length -= 4;
        ((uint8_t *)data.mutableBytes)[data.length-1] ^= 1;
        CHECK([data writeToFile:shot atomically:YES]);
        run(board, @[@"screenshot", shot, current], 2);
        data.length -= 12;
        CHECK([data writeToFile:shot atomically:YES]);
        run(board, @[@"screenshot", shot, current], 2);
        CHECK([plainPNG(50, 80, NO, YES) writeToFile:shot atomically:YES]);
        run(board, @[@"screenshot", shot, current], 2);
        CHECK([plainPNG(8192, 8193, NO, NO) writeToFile:shot atomically:YES]);
        run(board, @[@"screenshot", shot, current], 2);
        CHECK(board.changeCount == current.integerValue);
        CHECK([plainPNG(128, 16384, YES, NO) writeToFile:shot atomically:YES]);
        verify(board, @"screenshot", shot, 128, 16384);
        NSData *paste = [board dataForType:NSPasteboardTypePNG];
        NSData *secret = [@"private-value" dataUsingEncoding:NSUTF8StringEncoding];
        CHECK([paste rangeOfData:secret options:0 range:NSMakeRange(0, paste.length)].location == NSNotFound);
        verify(board, @"screenshot", jpg, 96, 160);
        verify(board, @"screenshot", png, 16384, 128);
        verify(board, @"copy", jpg, 96, 160);
        verify(board, @"copy", heic, 4096, 3072);
        verify(board, @"copy", png, 8192, 64);
        fixture(jpg, @"public.jpeg", 2560, 1920, 1);
        verify(board, @"copy", jpg, 2560, 1920);
        verifyCamera(board, jpg);
        run(board, @[@"copy", jpg, @(board.changeCount).stringValue, marker, @"active"], 0);
        [board releaseGlobally];
        puts("OK: private clipboard, count + generation guards, PNG pass-through, metadata, corruption, long shots, rotation, HEIC, camera");
    }
    return 0;
}
