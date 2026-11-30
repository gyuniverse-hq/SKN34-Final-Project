import { File as LocalFile } from 'expo-file-system';
import { ImageManipulator, SaveFormat } from 'expo-image-manipulator';
import type { ImagePickerAsset } from 'expo-image-picker';
import { Platform } from 'react-native';

export const COMMUNITY_PHOTO_MAX_BYTES = 2 * 1024 * 1024;

async function photoByteSize(photo: ImagePickerAsset): Promise<number> {
  if (photo.file?.size != null) return photo.file.size;
  if (photo.fileSize != null) return photo.fileSize;
  if (Platform.OS === 'web') return (await (await fetch(photo.uri)).blob()).size;
  return new LocalFile(photo.uri).size;
}

/** Gallery URIs (`content://`, `ph://`) display in Image but fail FormData upload — always rewrite to a local JPEG. */
export async function prepareCommunityPhoto(photo: ImagePickerAsset): Promise<ImagePickerAsset | null> {
  for (const [maxSide, quality] of [[1280, 0.82], [960, 0.65]]) {
    const context = ImageManipulator.manipulate(photo.uri);
    if (Math.max(photo.width, photo.height) > maxSide) {
      context.resize(photo.width >= photo.height ? { width: maxSide } : { height: maxSide });
    }
    const rendered = await context.renderAsync();
    const saved = await rendered.saveAsync({ format: SaveFormat.JPEG, compress: quality });
    const prepared = {
      ...photo, ...saved, fileName: 'look.jpg', mimeType: 'image/jpeg', fileSize: undefined, file: undefined,
    };
    const preparedSize = await photoByteSize(prepared);
    if (preparedSize > 0 && preparedSize <= COMMUNITY_PHOTO_MAX_BYTES) {
      return { ...prepared, fileSize: preparedSize };
    }
  }
  return null;
}
