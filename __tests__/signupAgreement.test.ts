import { signupAgreement as appAgreement } from '@/constants/signupAgreement';
import { signupAgreement as webAgreement } from '@/web/src/signupAgreement';

test('the standalone web signup retains the app Korean agreement, including AR voice disclosure', () => {
  expect(webAgreement.ko).toEqual(appAgreement.ko);
});
