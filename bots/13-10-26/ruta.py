# ruta.py
import heapq

def optimizar_recoleccion_gemas(grafo, gemas, origen, destino, W, p):
    """
    Resuelve el problema de recolección de gemas con capacidad limitada 
    utilizando el algoritmo de Dijkstra sobre un grafo de espacio de estados.
    """
    
    # Configuración del estado inicial (origen, gemas_cargadas, gemas_depositadas)
    gemas_origen = gemas.get(origen, 0)
    if origen == destino:
        init_w = 0
        init_d = min(p, gemas_origen)
    else:
        init_w = min(W, gemas_origen)
        init_d = 0
        
    # Cola de prioridad: almacena tuplas (coste_acumulado, vértice_actual, gemas_cargadas, gemas_depositadas)
    pq = [(0, origen, init_w, init_d)]
    
    # Diccionario para almacenar el coste mínimo conocido para llegar a cada estado (u, w, d)
    dist = {(origen, init_w, init_d): 0}
    
    # Diccionario de padres para reconstruir la ruta final una vez hallada la solución
    padre = {(origen, init_w, init_d): None}
    
    while pq:
        coste_actual, u, w, d = heapq.heappop(pq)
        
        # Condición de éxito: Llegamos al destino y hemos depositado suficientes gemas
        if u == destino and d >= p:
            ruta = []
            estado_actual = (u, w, d)
            while estado_actual is not None:
                ruta.append(estado_actual[0])
                estado_actual = padre[estado_actual]
            ruta.reverse()
            return {"ruta": ruta, "coste": coste_actual}
            
        # Si extraemos un estado con un coste mayor al mínimo registrado, lo descartamos
        if coste_actual > dist.get((u, w, d), float('inf')):
            continue
            
        # Explorar vecinos en el grafo original
        for v, coste_arista in grafo.get(u, {}).items():
            nuevo_coste = coste_actual + coste_arista
            gemas_v = gemas.get(v, 0)
            
            # Transición de estados dependiente de si el vecino es el destino o no
            if v == destino:
                nuevo_w = 0
                nuevo_d = min(p, d + w + gemas_v)
            else:
                nuevo_w = min(W, w + gemas_v)
                nuevo_d = d
                
            nuevo_estado = (v, nuevo_w, nuevo_d)
            
            # Si encontramos un camino más barato hacia este estado específico, actualizamos
            if nuevo_coste < dist.get(nuevo_estado, float('inf')):
                dist[nuevo_estado] = nuevo_coste
                padre[nuevo_estado] = (u, w, d)
                heapq.heappush(pq, (nuevo_coste, v, nuevo_w, nuevo_d))
                
    # Si la cola se vacía y no se alcanzó la cuota, no hay solución viable
    return {"ruta": [], "coste": float('inf')}