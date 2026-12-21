// bash native/build.sh test — exercise the actual CLI across processes without
// writing the general clipboard, opening Finder, or changing sidebar favorites.
#import <AppKit/AppKit.h>
#import <ImageIO/ImageIO.h>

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
    CGImageDestinationAddImage(dest, image, (__bridge CFDictionaryRef)metadata);
    CGImageRelease(image);
    CHECK(CGImageDestinationFinalize(dest));
    CFRelease(dest);
}

static void verify(NSPasteboard *board, NSString *file, size_t width, size_t height) {
    NSString *count = @(board.changeCount).stringValue;
    run(board, @[@"copy", file, count], 0);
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
        verify(board, jpg, 96, 160);
        verify(board, heic, 4096, 3072);
        verify(board, png, 8192, 64);
        [board releaseGlobally];
        puts("OK: private pasteboard, count guard, invalid input, PNG-only, EXIF rotation, HEIC, panorama");
    }
    return 0;
}
