class APIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class BrokerError(APIError):
    def __init__(self, code: str = "BROKER_ERROR"):
        # Broker descriptions can echo credentials or personal data. Do not relay them.
        super().__init__(502, code, "cTrader rejected the request. Inspect the code and account permissions.")


class ConnectionLost(APIError):
    def __init__(self):
        super().__init__(503, "BROKER_DISCONNECTED", "cTrader connection lost; query account state before acting again.")


class BrokerTimeout(APIError):
    def __init__(self):
        super().__init__(504, "BROKER_TIMEOUT", "No broker response arrived before the deadline.")
