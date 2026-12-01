import * as WebBrowser from 'expo-web-browser';
import React from 'react';
import renderer, { act } from 'react-test-renderer';
import { openYoutubeVideo } from '@/components/celeb/VideoCard';
import { YoutubePlayer } from '@/components/celeb/YoutubePlayer';

jest.mock('expo-constants', () => ({
  __esModule: true,
  default: { executionEnvironment: 'storeClient', expoConfig: {} },
  ExecutionEnvironment: { StoreClient: 'storeClient' },
}));
jest.mock('expo-router', () => ({
  useFocusEffect: (callback: () => () => void) => {
    const { useEffect } = require('react') as typeof import('react');
    useEffect(callback, [callback]);
  },
}));
jest.mock('react-native-webview', () => ({ WebView: 'MockWebView' }));
jest.mock('expo-web-browser', () => ({ openBrowserAsync: jest.fn() }));

test('loads the official player with the start time and Expo Go identity', async () => {
  let screen!: renderer.ReactTestRenderer;
  await act(async () => { screen = renderer.create(<YoutubePlayer videoId="1qj6SactPVM" startSeconds={1582} title="Video" />); });
  const player = screen.root.findByProps({ accessibilityLabel: 'Video' });
  expect(player.props.source).toEqual({
    uri: 'https://www.youtube.com/embed/1qj6SactPVM?playsinline=1&start=1582',
    headers: { Referer: 'https://host.exp.exponent' },
  });
  expect(player.props.mediaPlaybackRequiresUserAction).toBe(true);
  await act(async () => { screen.unmount(); });
});

test.each([[0, ''], [1582, '&t=1582s']])('opens YouTube in the current task at %s seconds', (seconds, suffix) => {
  openYoutubeVideo('1qj6SactPVM', seconds);
  expect(WebBrowser.openBrowserAsync).toHaveBeenLastCalledWith(`https://www.youtube.com/watch?v=1qj6SactPVM${suffix}`, { createTask: false });
});
