import renderer, { act } from 'react-test-renderer';
import { SkinCamera } from '@/components/skin/SkinCamera';
import { Button } from '@/components/ui/Button';

jest.mock('@/lib/skinAnalysis', () => ({ getSkinCameraView: () => 'NativeSkinCamera' }));
jest.mock('@/lib/i18n', () => ({ useI18n: () => ({ t: (key: string) => key }) }));
jest.mock('@expo/vector-icons/Ionicons', () => 'Ionicons');
jest.mock('react-native-webview', () => ({ WebView: 'WebView' }));

it('offers manual capture when a single face is detected without waiting for auto capture', async () => {
  let screen!: renderer.ReactTestRenderer;
  const props = { onCapture: jest.fn(), onWebEvent: jest.fn() };
  await act(async () => { screen = renderer.create(<SkinCamera {...props} state={{ guidance: 'distance', progress: 0 }} />); });
  const button = screen.root.findByType(Button);
  expect(button.props.disabled).toBe(false);
  await act(async () => { button.props.onPress(); });
  expect(screen.root.findByType('NativeSkinCamera' as never).props.captureRequest).toBe(1);
  await act(async () => { screen.update(<SkinCamera {...props} state={{ guidance: 'multipleFaces', progress: 0 }} />); });
  expect(screen.root.findByType(Button).props.disabled).toBe(true);
  await act(async () => { screen.update(<SkinCamera {...props} state={{ guidance: 'noFace', progress: 0 }} />); });
  expect(screen.root.findByType(Button).props.disabled).toBe(true);
  await act(async () => { screen.unmount(); });
});
