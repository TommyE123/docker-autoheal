import { Button, Spinner } from "react-bootstrap";

/** Submit button that is disabled and shows a spinner while saving. */
function SaveButton({ pending, children }) {
  return (
    <Button type="submit" variant="primary" disabled={pending}>
      {pending ? (
        <Spinner animation="border" size="sm" className="me-1" />
      ) : (
        <i className="bi bi-save me-1"></i>
      )}
      {children}
    </Button>
  );
}

export default SaveButton;
