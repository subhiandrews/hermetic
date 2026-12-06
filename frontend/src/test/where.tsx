import { useEffect } from "react";
import { useLocation, type Location } from "react-router-dom";

/** Reports the router's location to a test every time it changes. */
export function Where({ onChange }: { onChange: (location: Location) => void }) {
  const location = useLocation();
  useEffect(() => {
    onChange(location);
  }, [location, onChange]);
  return null;
}
