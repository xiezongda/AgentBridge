export default function BrandMark({ size = 40, className } = {}) {
  return (
    <img
      aria-hidden="true"
      alt=""
      className={className}
      src={`${import.meta.env.BASE_URL}favicon.svg`}
      width={size}
      height={size}
    />
  )
}
