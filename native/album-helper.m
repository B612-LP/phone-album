#import <AppKit/AppKit.h>
#import <CoreServices/CoreServices.h>
#import <ImageIO/ImageIO.h>

static int failure(const char *message) {
    fprintf(stderr, "album-helper: %s\n", message);
    return 2;
}

static NSPasteboard *clipboard(void) {
    const char *name = getenv("ALBUM_TEST_PASTEBOARD");
    if (!name) return NSPasteboard.generalPasteboard;
    NSString *test = [NSString stringWithUTF8String:name];
    NSArray *reserved = @[NSPasteboardNameGeneral, NSPasteboardNameFind, NSPasteboardNameFont,
                          NSPasteboardNameRuler, NSPasteboardNameDrag, @"com.apple.pasteboard.clipboard"];
    if (!test.length || [reserved containsObject:test]) return nil;
    return [NSPasteboard pasteboardWithName:test];
}

static NSData *imagePNG(NSURL *file) {
    CGImageSourceRef source = CGImageSourceCreateWithURL((__bridge CFURLRef)file, NULL);
    if (!source) return nil;
    // Always decode the primary image, not an embedded preview. Bake EXIF rotation
    // into the pixels; limit only the paste copy for very large panoramas/photos.
    NSDictionary *options = @{
        (id)kCGImageSourceCreateThumbnailFromImageAlways: @YES,
        (id)kCGImageSourceCreateThumbnailWithTransform: @YES,
        (id)kCGImageSourceThumbnailMaxPixelSize: @8192,
    };
    size_t index = CGImageSourceGetPrimaryImageIndex(source);
    CGImageRef image = CGImageSourceCreateThumbnailAtIndex(source, index, (__bridge CFDictionaryRef)options);
    CFRelease(source);
    if (!image) return nil;

    // Encode from pixels instead of copying the file's metadata (GPS, EXIF, etc.).
    NSMutableData *png = [NSMutableData data];
    CGImageDestinationRef dest = CGImageDestinationCreateWithData(
        (__bridge CFMutableDataRef)png, CFSTR("public.png"), 1, NULL);
    if (dest) CGImageDestinationAddImage(dest, image, NULL);
    CGImageRelease(image);
    BOOL ok = dest && CGImageDestinationFinalize(dest);
    if (dest) CFRelease(dest);
    return ok ? png : nil;
}

static int copyImage(NSPasteboard *board, NSURL *file, const char *expectedCount) {
    char *end;
    errno = 0;
    long expected = strtol(expectedCount, &end, 10);
    if (*expectedCount < '0' || *expectedCount > '9' || *end || errno || expected < 0)
        return failure("invalid expected pasteboard count");
    if (board.changeCount != expected) return 3;

    NSData *png = imagePNG(file);
    NSPasteboardItem *item = [NSPasteboardItem new];
    if (!png.length || ![item setData:png forType:NSPasteboardTypePNG])
        return failure("cannot convert image to PNG");

    // AppKit has no atomic compare-and-write. Check again after all slow work,
    // immediately before clearing; never try to restore or retry over newer data.
    if (board.changeCount != expected) return 3;
    [board prepareForNewContentsWithOptions:NSPasteboardContentsCurrentHostOnly];
    if (![board writeObjects:@[item]]) return failure("pasteboard write failed");
    return 0;
}

// macOS 27 still exposes the Finder/Open-panel Favorites list via CoreServices.
// Keep the deprecated API here, and verify the visible state after each change.
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
static int findFavorite(LSSharedFileListRef list, NSURL *folder, id *matched) {
    NSArray *snapshot = CFBridgingRelease(LSSharedFileListCopySnapshot(list, NULL));
    if (!snapshot) return failure("cannot read Finder favorites");
    for (id object in snapshot) {
        LSSharedFileListItemRef item = (__bridge LSSharedFileListItemRef)object;
        NSURL *url = CFBridgingRelease(LSSharedFileListItemCopyResolvedURL(item,
            kLSSharedFileListNoUserInteraction | kLSSharedFileListDoNotMountVolumes, NULL));
        // Never match by display name: several unrelated folders may have the same name.
        if (!url.isFileURL || ![url.standardizedURL.path isEqualToString:folder.path]) continue;
        NSNumber *hidden = CFBridgingRelease(LSSharedFileListItemCopyProperty(item, kLSSharedFileListItemHidden));
        if (!hidden.boolValue) {
            if (matched) *matched = object;
            return 0;
        }
    }
    return 1;
}

static int favoriteOperation(LSSharedFileListRef list, NSURL *folder, NSString *command) {
    id match = nil;
    int state = findFavorite(list, folder, &match);
    if (state == 2 || [command isEqualToString:@"check-favorite"]) return state;
    BOOL add = [command isEqualToString:@"favorite"];
    if (add == (match != nil)) return 0;
    if (add) {
        NSDictionary *properties = @{(__bridge id)kLSSharedFileListItemHidden: @NO};
        LSSharedFileListItemRef inserted = LSSharedFileListInsertItemURL(list, kLSSharedFileListItemLast,
            (__bridge CFStringRef)folder.lastPathComponent, NULL, (__bridge CFURLRef)folder,
            (__bridge CFDictionaryRef)properties, NULL);
        if (!inserted) return failure("cannot add Finder favorite");
        CFRelease(inserted);
    } else if (LSSharedFileListItemRemove(list, (__bridge LSSharedFileListItemRef)match) != noErr) {
        return failure("cannot remove Finder favorite");
    }
    state = findFavorite(list, folder, NULL);
    if (state == 2) return state;
    return state == (add ? 0 : 1) ? 0 : failure("Finder did not confirm favorites change");
}

static int favorite(NSURL *folder, NSString *command) {
    BOOL directory = NO;
    if (![NSFileManager.defaultManager fileExistsAtPath:folder.path isDirectory:&directory] || !directory)
        return failure("expected an existing folder");
    LSSharedFileListRef list = LSSharedFileListCreate(NULL, kLSSharedFileListFavoriteItems, NULL);
    if (!list) return failure("Finder favorites unavailable");
    int result = favoriteOperation(list, folder.standardizedURL, command);
    CFRelease(list);
    return result;
}
#pragma clang diagnostic pop

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *command = argc > 1 ? @(argv[1]) : nil;
        BOOL count = argc == 2 && [command isEqualToString:@"count"];
        if (count || (argc == 4 && [command isEqualToString:@"copy"] && *argv[2])) {
            NSPasteboard *board = clipboard();
            if (!board) return failure("invalid pasteboard");
            if (!count) return copyImage(board, [NSURL fileURLWithPath:@(argv[2])], argv[3]);
            printf("%ld\n", (long)board.changeCount);
            return 0;
        }
        if (argc == 3 && *argv[2] && [@[@"favorite", @"unfavorite", @"check-favorite"] containsObject:command])
            return favorite([NSURL fileURLWithPath:@(argv[2]) isDirectory:YES], command);
        return failure("usage: album-helper count | copy FILE EXPECTED_COUNT | "
                       "{favorite|unfavorite|check-favorite} FOLDER");
    }
}
