// Small inline icons: no icon font or external file to load.
interface IconProps {
  size?: number;
}

function Svg({ size = 14, strokeWidth = 2, children }: IconProps & { strokeWidth?: number; children: React.ReactNode }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      {children}
    </svg>
  );
}

export const CrossIcon = ({ size = 12 }: IconProps) => (
  <Svg size={size} strokeWidth={3}>
    <path d="M6 6l12 12M18 6L6 18" />
  </Svg>
);
export const CheckIcon = ({ size = 12 }: IconProps) => (
  <Svg size={size} strokeWidth={3}>
    <path d="M5 12.5l4.5 4.5L19 7.5" />
  </Svg>
);
export const DashIcon = ({ size = 12 }: IconProps) => (
  <Svg size={size} strokeWidth={3}>
    <path d="M5 12h14" />
  </Svg>
);
export const ChevronRight = ({ size = 16 }: IconProps) => (
  <Svg size={size} strokeWidth={2.2}>
    <path d="M9 6l6 6-6 6" />
  </Svg>
);
export const ChevronLeft = ({ size = 14 }: IconProps) => (
  <Svg size={size} strokeWidth={2.4}>
    <path d="M15 6l-6 6 6 6" />
  </Svg>
);
export const CopyIcon = ({ size = 15 }: IconProps) => (
  <Svg size={size}>
    <rect x="9" y="9" width="11" height="11" rx="2" />
    <path d="M5 15V6a2 2 0 012-2h9" />
  </Svg>
);
export const SearchIcon = ({ size = 16 }: IconProps) => (
  <Svg size={size}>
    <circle cx="11" cy="11" r="7" />
    <path d="M20 20l-3.5-3.5" />
  </Svg>
);
export const SunIcon = ({ size = 16 }: IconProps) => (
  <Svg size={size}>
    <circle cx="12" cy="12" r="4" />
    <path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" />
  </Svg>
);
export const MoonIcon = ({ size = 16 }: IconProps) => (
  <Svg size={size}>
    <path d="M21 12.8A9 9 0 1111.2 3a7 7 0 009.8 9.8z" />
  </Svg>
);
export const LogoIcon = ({ size = 16 }: IconProps) => (
  <Svg size={size} strokeWidth={2.2}>
    <path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z" />
    <path d="M12 12l8-4.5M12 12v9M12 12L4 7.5" />
  </Svg>
);
