import { SidecarBridge } from './api/sidecarBridge';
import { mountApp } from './appMount';

const boot = (): void => {
  mountApp(new SidecarBridge());
};

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot, { once: true });
} else {
  boot();
}
