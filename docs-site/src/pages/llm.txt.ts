import { readFile } from 'node:fs/promises';
import { publicDir } from 'astro:config/server';

export async function GET() {
  return new Response(await readFile(new URL('llms.txt', publicDir), 'utf8'), {
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}
