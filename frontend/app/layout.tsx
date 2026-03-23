import type { Metadata } from "next";

import "./globals.css";

export const metadata: Metadata = {
  title: "PSD Batch Generator",
  description: "Map PSD layers to CSV columns and export images in bulk.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="vi">
      <body>{children}</body>
    </html>
  );
}

