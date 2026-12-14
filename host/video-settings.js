import { readFileSync } from 'node:fs';
import { mkdir, rename, writeFile } from 'node:fs/promises';
import { dirname } from 'node:path';
import { randomUUID } from 'node:crypto';
import { videoProfiles } from './composite.js';

const legacyProfiles = new Map([['720p20', '720p30'], ['1080p10', '1080p30']]);

export function validateVideoProfile(profile) {
  profile = legacyProfiles.get(profile) ?? profile;
  if (typeof profile !== 'string' || !Object.hasOwn(videoProfiles, profile)) throw new Error('请选择 360p/30帧、480p/30帧、720p/30帧或1080p/30帧');
  return profile;
}
export function createVideoSettings(file, fallback = '720p30') {
  let profile = validateVideoProfile(fallback);
  if (file) try { profile = validateVideoProfile(JSON.parse(readFileSync(file, 'utf8')).profile); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  return {
    get profile() { return profile; },
    async save(next) {
      next = validateVideoProfile(next);
      if (file) {
        await mkdir(dirname(file), { recursive: true });
        const temp = file + '.' + randomUUID() + '.tmp';
        await writeFile(temp, JSON.stringify({ profile: next }) + '\n', { mode: 0o600 });
        await rename(temp, file);
      }
      profile = next;
    }
  };
}
