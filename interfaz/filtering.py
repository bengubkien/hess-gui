"""Rechazo de muestras corrompidas en el transporte.

Cuando se pierden bytes en el enlace serie, el lector sigue el protocolo
correctamente pero sobre un hueco: toma el byte alto de una muestra y el byte
que venga despues, que suele pertenecer a la cabecera del paquete siguiente.
El resultado es un numero de 12 bits perfectamente valido, indistinguible de
una lectura buena si se la mira aislada. Por eso ni el control de rango ni el
de clave la atrapan.

Lo unico que la delata es que salta respecto de sus vecinas. La mediana movil
descarta una muestra aislada sin desplazar el nivel de las buenas, que es
justo lo que hace falta aqui.

No es el filtro IIR de la placa. Ese es un pasabajos de 1500 Hz que corre a
250 kHz sobre la senal medida, y alimenta el display de siete segmentos; la
telemetria transporta cuentas crudas sin filtrar, asi que el GUI nunca recibe
esa senal. Ademas un pasabajos no serviria para esto: repartiria la muestra
mala entre sus vecinas en vez de eliminarla.
"""
from collections import deque
from statistics import median


class Despiker:
    """Mediana movil por senal, para descartar muestras corrompidas.

    size=3 elimina una muestra danada aislada, que es el caso observado.
    size=5 tolera dos consecutivas, a costa de un retardo mayor.
    """

    def __init__(self, size: int = 3):
        if size < 3 or size % 2 == 0:
            raise ValueError("size debe ser impar y >= 3")
        self.size = size
        self._hist: dict[str, deque] = {}
        self.rejected = 0

    def push(self, name: str, value: float) -> float:
        """Devuelve el valor filtrado para una senal."""
        h = self._hist.get(name)
        if h is None:
            h = self._hist[name] = deque(maxlen=self.size)
        h.append(value)
        if len(h) < self.size:
            return value                    # aun sin historia suficiente
        out = median(h)
        # La mediana difiere del valor entrante casi siempre, aunque sea por el
        # ruido normal de la medicion. Solo se cuenta como rechazo cuando la
        # diferencia es grande, que es la firma de una muestra corrompida.
        if abs(value - out) > max(0.05 * abs(out), 0.05):
            self.rejected += 1
        return out

    def apply(self, values: dict) -> dict:
        """Filtra un diccionario completo de senal -> valor."""
        return {name: self.push(name, v) for name, v in values.items()}

    def reset(self):
        self._hist.clear()
        self.rejected = 0
