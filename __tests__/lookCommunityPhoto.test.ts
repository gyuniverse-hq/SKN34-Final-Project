import type { ImagePickerAsset } from 'expo-image-picker';
import { prepareCommunityPhoto } from '@/lib/lookCommunityPhoto';

const mockManipulate = jest.fn();
const mockSize = jest.fn();

jest.mock('expo-file-system', () => ({
  File: class {
    size: number;
    constructor(uri: string) {
      this.size = mockSize(uri);
    }
  },
}));
jest.mock('expo-image-manipulator', () => ({
  ImageManipulator: { manipulate: (uri: string) => mockManipulate(uri) },
  SaveFormat: { JPEG: 'jpeg' },
}));

function stubManipulator(saved: { uri: string; width: number; height: number }) {
  const resize = jest.fn();
  const saveAsync = jest.fn().mockResolvedValue(saved);
  mockManipulate.mockReturnValue({ resize, renderAsync: async () => ({ saveAsync }) });
  return { resize, saveAsync };
}

test('resizes an oversize portrait and uses the resulting JPEG for upload', async () => {
  const photo: ImagePickerAsset = {
    uri: 'file:///portrait.heic', width: 2160, height: 3000, mimeType: 'image/heic', fileSize: 5_000_000,
  };
  const { resize, saveAsync } = stubManipulator({ uri: 'file:///prepared.jpg', width: 922, height: 1280 });
  mockSize.mockReturnValue(310_000);

  expect(await prepareCommunityPhoto(photo)).toMatchObject({
    uri: 'file:///prepared.jpg', mimeType: 'image/jpeg', fileSize: 310_000,
  });
  expect(mockManipulate).toHaveBeenCalledWith(photo.uri);
  expect(resize).toHaveBeenCalledWith({ height: 1280 });
  expect(saveAsync).toHaveBeenCalledWith({ format: 'jpeg', compress: 0.82 });
});

test('rewrites a gallery content URI even when the JPEG is already small enough', async () => {
  const photo: ImagePickerAsset = {
    uri: 'content://media/external/images/1', width: 640, height: 480, mimeType: 'image/jpeg', fileSize: 120_000,
  };
  stubManipulator({ uri: 'file:///cache/look.jpg', width: 640, height: 480 });
  mockSize.mockReturnValue(95_000);

  expect(await prepareCommunityPhoto(photo)).toMatchObject({
    uri: 'file:///cache/look.jpg', mimeType: 'image/jpeg', fileName: 'look.jpg', fileSize: 95_000,
  });
  expect(mockManipulate).toHaveBeenCalledWith(photo.uri);
});
