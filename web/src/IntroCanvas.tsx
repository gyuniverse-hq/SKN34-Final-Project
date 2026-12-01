import { useEffect, useRef } from "react";
import * as THREE from "three";

/** Soft blush orb field behind the story chapters. */
export function IntroCanvas({ reducedMotion }: { reducedMotion: boolean }) {
  const host = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = host.current;
    if (!el) return;

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 100);
    camera.position.z = 6.2;

    const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    renderer.setClearColor(0x000000, 0);
    el.appendChild(renderer.domElement);

    const glow = new THREE.Group();
    scene.add(glow);

    const palette = [0xd99286, 0x8f4a44, 0xe8d6cc, 0xc9b2a6, 0xffffff];
    const spheres: { mesh: THREE.Mesh; speed: number; phase: number }[] = [];

    for (let i = 0; i < 14; i++) {
      const geo = new THREE.SphereGeometry(0.18 + Math.random() * 0.55, 32, 32);
      const mat = new THREE.MeshStandardMaterial({
        color: palette[i % palette.length],
        roughness: 0.28,
        metalness: 0.35,
        transparent: true,
        opacity: 0.55 + Math.random() * 0.3,
      });
      const mesh = new THREE.Mesh(geo, mat);
      mesh.position.set(
        (Math.random() - 0.5) * 8,
        (Math.random() - 0.5) * 5,
        (Math.random() - 0.5) * 3,
      );
      glow.add(mesh);
      spheres.push({ mesh, speed: 0.15 + Math.random() * 0.35, phase: Math.random() * Math.PI * 2 });
    }

    const dustGeo = new THREE.BufferGeometry();
    const dustCount = reducedMotion ? 80 : 280;
    const positions = new Float32Array(dustCount * 3);
    for (let i = 0; i < dustCount; i++) {
      positions[i * 3] = (Math.random() - 0.5) * 14;
      positions[i * 3 + 1] = (Math.random() - 0.5) * 9;
      positions[i * 3 + 2] = (Math.random() - 0.5) * 6;
    }
    dustGeo.setAttribute("position", new THREE.BufferAttribute(positions, 3));
    const dust = new THREE.Points(
      dustGeo,
      new THREE.PointsMaterial({
        color: 0xf3ece7,
        size: 0.035,
        transparent: true,
        opacity: 0.65,
        depthWrite: false,
      }),
    );
    scene.add(dust);

    scene.add(new THREE.AmbientLight(0xf3ece7, 0.85));
    const key = new THREE.PointLight(0xd99286, 2.1, 20);
    key.position.set(2.5, 2, 4);
    scene.add(key);
    const fill = new THREE.PointLight(0x8f4a44, 1.2, 18);
    fill.position.set(-3, -1.5, 2);
    scene.add(fill);

    let frame = 0;
    let running = true;
    const clock = new THREE.Clock();

    function resize() {
      const w = el!.clientWidth;
      const h = el!.clientHeight;
      camera.aspect = w / Math.max(h, 1);
      camera.updateProjectionMatrix();
      renderer.setSize(w, h, false);
    }
    resize();
    const ro = new ResizeObserver(resize);
    ro.observe(el);

    const onMove = (event: PointerEvent) => {
      if (reducedMotion) return;
      const x = (event.clientX / window.innerWidth - 0.5) * 0.6;
      const y = (event.clientY / window.innerHeight - 0.5) * 0.4;
      camera.position.x += (x - camera.position.x) * 0.04;
      camera.position.y += (-y - camera.position.y) * 0.04;
      camera.lookAt(0, 0, 0);
    };
    window.addEventListener("pointermove", onMove);

    function tick() {
      if (!running) return;
      frame = requestAnimationFrame(tick);
      const t = clock.getElapsedTime();
      if (!reducedMotion) {
        glow.rotation.y = t * 0.08;
        for (const s of spheres) {
          s.mesh.position.y += Math.sin(t * s.speed + s.phase) * 0.002;
          s.mesh.rotation.x = t * 0.12 + s.phase;
        }
        dust.rotation.y = t * 0.03;
      }
      renderer.render(scene, camera);
    }
    tick();

    return () => {
      running = false;
      cancelAnimationFrame(frame);
      window.removeEventListener("pointermove", onMove);
      ro.disconnect();
      renderer.dispose();
      dustGeo.dispose();
      for (const s of spheres) {
        s.mesh.geometry.dispose();
        (s.mesh.material as THREE.Material).dispose();
      }
      (dust.material as THREE.Material).dispose();
      if (renderer.domElement.parentElement === el) el.removeChild(renderer.domElement);
    };
  }, [reducedMotion]);

  return <div className="intro-canvas" ref={host} aria-hidden="true" />;
}
