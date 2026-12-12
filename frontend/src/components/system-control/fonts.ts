import { Sora, Inter, Instrument_Serif } from 'next/font/google';

// Headings: Sora (final choice pending: swap here, e.g. Manrope, Space_Grotesk, Plus_Jakarta_Sans).
// If you swap the heading font, keep the CSS variable name --font-sora, or search and replace it in Hero.tsx and Sections.tsx.
export const sora = Sora({ subsets: ['latin'], weight: ['300', '400', '500', '600', '700'], variable: '--font-sora', display: 'swap' });
export const inter = Inter({ subsets: ['latin'], weight: ['400', '500', '600'], variable: '--font-inter', display: 'swap' });
export const instrumentSerif = Instrument_Serif({ subsets: ['latin'], weight: '400', style: 'italic', variable: '--font-instrument', display: 'swap' });
