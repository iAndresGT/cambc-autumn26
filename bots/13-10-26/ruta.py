import heapq
import itertools

def optimizar_recoleccion_gemas_con_respawn(grafo, gemas, T, origen, destino, W, p, MAX_ESPERA):
    # Generador para desempatar en la cola de prioridad (heapq no puede comparar diccionarios)
    tiebreaker = itertools.count()
    
    gemas_origen = gemas.get(origen, 0)
    if origen == destino:
        init_w = 0
        init_d = min(p, gemas_origen)
    else:
        init_w = min(W, gemas_origen)
        init_d = 0
        
    # El estado inicial ahora lleva un diccionario de cuándo estará disponible cada campamento
    # Inicialmente, todos están disponibles en el tiempo 0
    tiempos_disp_inicial = {nodo: 0 for nodo in gemas.keys()}
    
    # Si recogimos gemas en el origen, lo ponemos en cooldown
    if gemas_origen > 0:
        tiempos_disp_inicial[origen] = T.get(origen, 0)

    # Cola: (coste, id_desempate, u, w, d, tiempos_disponibilidad, ruta_parcial)
    # Metemos la ruta en la cola para no tener conflictos con el diccionario 'padre' al sobrescribir estados
    pq = [(0, next(tiebreaker), origen, init_w, init_d, tiempos_disp_inicial, [origen])]
    
    # Memoización basada SOLO en (u, w, d) para evitar la explosión exponencial
    dist = {(origen, init_w, init_d): 0}
    
    while pq:
        coste_actual, _, u, w, d, tiempos_disp, ruta_actual = heapq.heappop(pq)
        
        # Condición de éxito (no cambia)
        if u == destino and d >= p:
            return {"ruta": ruta_actual, "coste": coste_actual}
            
        # Si extraemos un estado obsoleto, lo descartamos
        if coste_actual > dist.get((u, w, d), float('inf')):
            continue
            
        for v, coste_arista in grafo.get(u, {}).items():
            tiempo_llegada = coste_actual + coste_arista
            gemas_v = gemas.get(v, 0)
            tiempo_respawn_v = tiempos_disp.get(v, 0)
            
            # --- LÓGICA DE RESPAWN HEURÍSTICA ---
            nuevo_coste = tiempo_llegada
            gemas_recolectadas = 0
            nuevos_tiempos_disp = tiempos_disp.copy()
            
            if v == destino:
                # El destino (B) no tiene respawn de gemas, solo sirve para depositar
                gemas_recolectadas = 0
                nuevo_w = 0
                nuevo_d = min(p, d + w)
            else:
                # Si el nodo tiene gemas, evaluamos si esperar o pasar de largo
                if gemas_v > 0:
                    if tiempo_llegada >= tiempo_respawn_v:
                        # Llegamos y el campamento está listo
                        gemas_recolectadas = gemas_v
                        nuevos_tiempos_disp[v] = tiempo_llegada + T.get(v, 0)
                    else:
                        # HEURÍSTICA: Decidimos esperar a que reaparezca
                        # (Opcional: podrías poner un límite, e.g., if tiempo_respawn_v - tiempo_llegada < MAX_ESPERA)
                        tiempo_espera = tiempo_respawn_v - tiempo_llegada

                        # --- NUEVO LÍMITE DE ESPERA ---
                        if tiempo_espera <= MAX_ESPERA:
                            # Decidimos esperar a que reaparezca
                            nuevo_coste += tiempo_espera
                            gemas_recolectadas = gemas_v
                            nuevos_tiempos_disp[v] = nuevo_coste + T.get(v, 0)
                        else:
                            # La espera es demasiado larga, pasamos sin recolectar
                            gemas_recolectadas = 0
                            # El tiempo de respawn se mantiene igual
                
                nuevo_w = min(W, w + gemas_recolectadas)
                nuevo_d = d
                
            nuevo_estado = (v, nuevo_w, nuevo_d)
            
            # Comprobamos la distancia usando el estado relajado (u, w, d)
            if nuevo_coste < dist.get(nuevo_estado, float('inf')):
                dist[nuevo_estado] = nuevo_coste
                nueva_ruta = list(ruta_actual) + [v]
                heapq.heappush(pq, (nuevo_coste, next(tiebreaker), v, nuevo_w, nuevo_d, nuevos_tiempos_disp, nueva_ruta))
                
    return {"ruta": [], "coste": float('inf')}


if __name__ == "__main__":
    # 1. Grafo: Costes de aristas
    grafo = {
        'A':  {'B': 5, 'C1': 2, 'C2': 3, 'C3': 4},
        'B':  {'A': 5, 'C1': 3, 'C2': 2, 'C3': 3},
        'C1': {'A': 2, 'B': 3, 'C2': 2, 'C3': 2, 'C1': 8}, 
        'C2': {'A': 3, 'B': 2, 'C1': 2, 'C3': 1, 'C2': 9}, 
        'C3': {'A': 4, 'B': 3, 'C1': 2, 'C2': 1, 'C3': 7}  
    }

    # 2. Gemas por vértice[cite: 2]
    gemas = {
        'A': 0, 'B': 0,
        'C1': 2, 'C2': 3, 'C3': 1
    }

    # 3. NUEVO: Tiempos de reaparición (Cooldown) por vértice
    # A y B no tienen respawn, C1 tarda mucho, C2 es medio, C3 es rápido
    T = {
        'A': 0, 'B': 0,
        'C1': 15, # Reaparece cada 15 uds de tiempo (¡muy lento!)
        'C2': 6,  # Reaparece cada 6 uds de tiempo
        'C3': 2   # Reaparece cada 2 uds de tiempo (muy rápido)
    }

    # 4. Parámetros[cite: 2]
    origen = 'A'
    destino = 'B'
    W = 4   
    p = 6   
    MAX_ESPERA = 3  # NUEVO: Límite de paciencia

    # 5. Ejecutar
    print("\n" + "="*60)
    print("💎 OPTIMIZACIÓN DE RECOLECCIÓN DE GEMAS CON RESPAWN 💎")
    print("="*60)
    print(f"📍 Origen: {origen}  |  🏁 Destino: {destino}")
    print(f"🎒 Capacidad (W): {W}  |  🎯 Cuota (p): {p}")
    print(f"⏱️  Max Espera  : {MAX_ESPERA}")
    print("-" * 60)
    
    resultado = optimizar_recoleccion_gemas_con_respawn(
        grafo, gemas, T, origen, destino, W, p, MAX_ESPERA
    )

    if resultado["coste"] != float('inf'):
        print("✅ ¡Misión completada con éxito!")
        print(f"💰 Coste mínimo total (tiempo): {resultado['coste']}")
        print(f"🗺️  Ruta heurística seguida : {' ➔ '.join(resultado['ruta'])}")
    else:
        print("❌ No fue posible encontrar una ruta (posiblemente por límite de espera estricto).")
        
    print("="*60 + "\n")